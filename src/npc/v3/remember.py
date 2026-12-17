"""Project-local terminal facts. No model calls, command execution or delivery writes.

The terminal triggers copy a small projection while the writer owns the task.
Later summaries never infer which attempt finished from a task's current state.
Sources recheck the original evidence at selection time, even before a queued
correction has been summarized.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

from . import oracle, policy, series_store
from .store import StoreError

_VERSION = 1
_FORMAT = 1
_LEASE = 60
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_METHODS = {
    "recovery": r"\b(?:recover(?:y|ing)?|resume|idempoten\w*|retry|retries|restart|replay)\b|恢复|幂等|重试|断点|重放",
    "regression": r"\b(?:regression|tests?|testing|pytest)\b|回归(?!属)|测试",
    "migration": r"\b(?:migrat\w+|backfill|upgrade|schema)\b|迁移|升级|回填",
}
_EXCLUDE = re.compile(
    r"\b(?:read[ -]?only|inspect|investigate|review only|query|status only|do not|don't|without changing)\b"
    r"|只读|仅查|(?:^|[。！？\s])(?:请)?(?:查询|查看)|调查|不修改|禁止|不要|无需|不得"
)
_EXTENSIONS = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".sql": "sql",
    ".rs": "rust",
    ".go": "go",
}


def method_for(task: dict) -> str | None:
    """The same fixed vocabulary is used for routing and for source attribution."""
    if task.get("kind", "code") != "code":
        return None
    text = f"{task.get('subject', '')} {task.get('description', '')}".casefold()
    if _EXCLUDE.search(text):
        return None
    hits = [name for name, pattern in _METHODS.items() if re.search(pattern, text)]
    if hits:
        return hits[0] if len(hits) == 1 else None
    if (
        task.get("scenario_ids")
        and task.get("write_scopes")
        and re.search(
            r"\b(?:fix|change|implement|add|update|modify|repair)\b|修改|实现|修复|新增",
            text,
        )
    ):
        return "scoped-change"
    return None


def path_types(task: dict) -> list[str]:
    return sorted(
        {
            _EXTENSIONS.get(Path(p).suffix.lower(), "other")
            for p in task.get("write_scopes") or []
            if isinstance(p, str) and p
        }
    )


def _installed(conn):
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='remember_projects'"
        ).fetchone()
        is not None
    )


def install(conn: sqlite3.Connection) -> None:
    """Opening a pre-learning database must not add tables or change user_version."""
    if (
        _installed(conn)
        and conn.execute(
            "SELECT 1 FROM remember_projects WHERE schema_version != ? LIMIT 1",
            (_VERSION,),
        ).fetchone()
    ):
        raise RuntimeError("unsupported Spine remember schema")


def _create(conn):
    # executescript would implicitly commit the surrounding BEGIN IMMEDIATE.
    conn.execute("""CREATE TABLE remember_projects(
        repo TEXT PRIMARY KEY, enabled INTEGER NOT NULL, schema_version INTEGER NOT NULL)""")
    conn.execute("""CREATE TABLE remember_events(
        event_id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT NOT NULL,
        goal_id TEXT NOT NULL, task_id TEXT, kind TEXT NOT NULL, status TEXT NOT NULL,
        revision INTEGER NOT NULL, facts TEXT NOT NULL,
        created_at REAL NOT NULL DEFAULT ((julianday('now') - 2440587.5) * 86400))""")
    conn.execute(
        "CREATE INDEX remember_goal ON remember_events(repo,goal_id,task_id,event_id)"
    )
    conn.execute("""CREATE TABLE remember_summaries(
        event_id INTEGER NOT NULL REFERENCES remember_events,
        format INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(event_id,format))""")
    conn.execute("""CREATE TABLE remember_leases(
        event_id INTEGER PRIMARY KEY REFERENCES remember_events,
        token TEXT, deadline REAL NOT NULL, failures INTEGER NOT NULL DEFAULT 0)""")
    for table in ("remember_events", "remember_summaries"):
        for op in ("UPDATE", "DELETE"):
            conn.execute(f"""CREATE TRIGGER immutable_{table}_{op} BEFORE {op} ON {table}
                BEGIN SELECT RAISE(ABORT,'immutable learning record'); END""")

    # No raw error, title, prompt, check contents or review enters the outbox.
    conn.execute("""CREATE TRIGGER remember_task AFTER UPDATE OF status ON tasks
        WHEN NEW.status != OLD.status AND NEW.status IN ('verified','failed','obsolete')
        BEGIN
          INSERT INTO remember_events(repo,goal_id,task_id,kind,status,revision,facts)
          SELECT g.repo_root, NEW.goal_id, NEW.task_id, 'task', NEW.status, NEW.revision,
            json_object(
              'previous', OLD.status, 'task_kind', CASE WHEN NEW.kind IN ('code','verify','final') THEN NEW.kind END,
              'goal_revision', g.revision, 'attempt_id', a.attempt_id,
              'attempts', stats.n, 'cost_usd', stats.cost, 'cost_unknown', stats.unknown,
              'rejected_attempts', stats.rejected, 'failed_attempts', stats.failed,
              'failure', CASE
                WHEN NEW.status='obsolete' THEN 'obsolete'
                WHEN NEW.status='verified' THEN NULL
                WHEN NEW.last_error IN ('budget_cap_exceeded','ancestor_budget_invalidated') THEN 'revoked'
                WHEN a.status='timed_out' THEN 'timeout'
                WHEN a.status='rejected' THEN 'rejected'
                WHEN a.status='failed' THEN 'execution'
                ELSE 'unknown' END,
              'contract_digest', CASE WHEN json_valid(g.contract_json)
                  THEN json_extract(g.contract_json,'$.contract_digest') END,
              'base_sha', CASE WHEN length(a.base_commit) IN (40,64) AND a.base_commit NOT GLOB '*[^a-f0-9]*'
                  THEN a.base_commit END,
              'candidate_sha', CASE WHEN length(a.candidate_commit) IN (40,64) AND a.candidate_commit NOT GLOB '*[^a-f0-9]*'
                  THEN a.candidate_commit END,
              'scenario_count', CASE WHEN json_valid(NEW.scenario_ids_json)
                  THEN json_array_length(NEW.scenario_ids_json) END,
              'result_digest', CASE WHEN g.contract_json IS NOT NULL AND json_valid(a.oracle_receipt_json)
                  THEN CASE WHEN length(json_extract(a.oracle_receipt_json,'$.result_digest'))=64
                    AND json_extract(a.oracle_receipt_json,'$.result_digest') NOT GLOB '*[^a-f0-9]*'
                    THEN json_extract(a.oracle_receipt_json,'$.result_digest') END END)
          FROM goals g JOIN remember_projects p ON p.repo=g.repo_root AND p.enabled=1
          LEFT JOIN attempts a ON a.attempt_id=COALESCE(OLD.owner_attempt_id,(
              SELECT attempt_id FROM attempts WHERE goal_id=NEW.goal_id AND task_id=NEW.task_id
              ORDER BY rowid DESC LIMIT 1)) AND a.task_id=NEW.task_id AND a.goal_id=g.goal_id
          CROSS JOIN (SELECT COUNT(*) n, TOTAL(actual_usd) cost,
              COUNT(*) FILTER (WHERE status='rejected') rejected,
              COUNT(*) FILTER (WHERE status IN ('timed_out','failed')) failed,
              COUNT(*) FILTER (WHERE usage_source='reserved' OR actual_usd IS NULL) unknown
              FROM attempts WHERE goal_id=NEW.goal_id AND task_id=NEW.task_id) stats
          WHERE g.goal_id=NEW.goal_id;
        END""")
    conn.execute("""CREATE TRIGGER remember_goal_closed AFTER UPDATE OF phase ON goals
        WHEN OLD.phase != NEW.phase AND NEW.phase IN ('verified','aborted')
          AND EXISTS (SELECT 1 FROM remember_projects WHERE repo=NEW.repo_root AND enabled=1)
        BEGIN
          INSERT INTO remember_events(repo,goal_id,kind,status,revision,facts)
          SELECT NEW.repo_root, NEW.goal_id, 'goal', NEW.phase, NEW.revision,
            json_object(
              'previous', OLD.phase,
              'contract_digest', CASE WHEN json_valid(NEW.contract_json)
                  THEN json_extract(NEW.contract_json,'$.contract_digest') END,
              'scenario_count', CASE WHEN json_valid(NEW.contract_json)
                  THEN json_array_length(NEW.contract_json,'$.scenario_ids') END,
              'base_sha', NEW.base_sha,
              'attempt_id', CASE WHEN json_valid(NEW.final_json)
                  THEN json_extract(NEW.final_json,'$.attempt_id') END,
              'candidate_sha', CASE WHEN json_valid(NEW.final_json)
                  THEN json_extract(NEW.final_json,'$.receipt.candidate_commit') END,
              'result_digest', CASE WHEN json_valid(NEW.final_json)
                  THEN json_extract(NEW.final_json,'$.receipt.result_digest') END,
              'cost_usd', (SELECT TOTAL(amount_usd) FROM budget_ledger
                  WHERE goal_id=NEW.goal_id AND entry_type IN ('settle','adjust')),
              'cost_unknown', (SELECT COUNT(*) FROM attempts WHERE goal_id=NEW.goal_id
                  AND (usage_source='reserved' OR actual_usd IS NULL)),
              'verified', COUNT(*) FILTER (WHERE status='verified'),
              'failed', COUNT(*) FILTER (WHERE status='failed'),
              'obsolete', COUNT(*) FILTER (WHERE status='obsolete'),
              'unfinished', COUNT(*) FILTER (WHERE status NOT IN ('verified','failed','obsolete')))
          FROM tasks WHERE goal_id=NEW.goal_id AND kind!='final';
        END""")
    # Revocations are still needed if a project is temporarily paused. A failed
    # budget request alone is not a human veto of a previously delivered proof.
    conn.execute("""CREATE TRIGGER remember_revocation AFTER UPDATE OF final_json ON goals
        WHEN OLD.final_json IS NOT NULL AND NEW.final_json IS NOT OLD.final_json
          AND EXISTS (SELECT 1 FROM remember_projects WHERE repo=OLD.repo_root)
        BEGIN
          INSERT INTO remember_events(repo,goal_id,kind,status,revision,facts)
          VALUES (OLD.repo_root,OLD.goal_id,'correction','revoked',OLD.revision,
            CASE WHEN json_valid(OLD.final_json) THEN json_object(
              'attempt_id',json_extract(OLD.final_json,'$.attempt_id'),
              'result_digest',json_extract(OLD.final_json,'$.receipt.result_digest'),
              'candidate_sha',json_extract(OLD.final_json,'$.receipt.candidate_commit'))
            ELSE '{}' END);
        END""")
    conn.execute("""CREATE TRIGGER remember_veto AFTER UPDATE OF status ON human_approvals
        WHEN OLD.status='pending' AND NEW.status='rejected'
          AND NEW.kind IN ('delivery','verification','evidence','evidence_review','learning_veto')
        BEGIN
          INSERT INTO remember_events(repo,goal_id,kind,status,revision,facts)
          SELECT g.repo_root,g.goal_id,'correction','vetoed',g.revision,'{}'
          FROM goals g JOIN remember_projects p ON p.repo=g.repo_root WHERE g.goal_id=NEW.goal_id;
        END""")
    conn.execute("""CREATE TRIGGER remember_late_cost AFTER UPDATE OF actual_usd ON attempts
        WHEN OLD.status IN ('verified','failed','timed_out','rejected') AND NEW.actual_usd > OLD.actual_usd
        BEGIN
          INSERT INTO remember_events(repo,goal_id,task_id,kind,status,revision,facts)
          SELECT g.repo_root,g.goal_id,NEW.task_id,'correction','cost_adjusted',g.revision,
            json_object('attempt_id',NEW.attempt_id,'cost_delta_usd',NEW.actual_usd-OLD.actual_usd)
          FROM goals g JOIN remember_projects p ON p.repo=g.repo_root WHERE g.goal_id=NEW.goal_id;
        END""")


def _repo(repo) -> str:
    return str(Path(repo).resolve())


def configure(store, repo, enabled: bool):
    if type(enabled) is not bool:
        raise ValueError("learning requires an explicit boolean decision")
    root = _repo(repo)
    with store._tx() as conn:
        if not _installed(conn):
            if not enabled:
                return
            _create(conn)
        conn.execute(
            """INSERT INTO remember_projects VALUES (?,?,?)
            ON CONFLICT(repo) DO UPDATE SET enabled=excluded.enabled""",
            (root, enabled, _VERSION),
        )


def enabled(conn, repo) -> bool:
    return (
        _installed(conn)
        and conn.execute(
            "SELECT 1 FROM remember_projects WHERE repo=? AND enabled=1", (_repo(repo),)
        ).fetchone()
        is not None
    )


def _record_challenge(conn, gid, observation):
    """Called in the same transaction as publication of a stable comparison."""
    if not _installed(conn):
        return
    base, candidate = observation["base"], observation["candidate"]
    facts = {
        "contract_digest": observation["original_digest"],
        "comparison_digest": observation["digest"],
        "suite_digest": observation["suite_digest"],
        "base_sha": base["sha"],
        "candidate_sha": candidate["sha"],
        "base_result": base["result_digest"],
        "result_digest": candidate["result_digest"],
        "fixed": len(observation["fixed"]),
        "regressed": len(observation["regressed"]),
        "still_failing": len(observation["still_failing"]),
        "scenario_count": len(base["checks"]),
        "candidate_passed": observation["candidate_passed"],
    }
    # A comparison against a delivered candidate can be filed on another
    # goal. While disabled keep only corrections to existing project proofs.
    uses = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='learn_uses'"
    ).fetchone()
    prior_use = (
        uses
        and conn.execute(
            """SELECT 1 FROM learn_uses u JOIN goals g
        ON g.repo_root=u.project WHERE g.goal_id=? AND u.phase IN ('loaded','uncertain') LIMIT 1""",
            (gid,),
        ).fetchone()
    )
    conn.execute(
        """INSERT INTO remember_events(repo,goal_id,kind,status,revision,facts)
        SELECT g.repo_root,g.goal_id,'correction','challenged',g.revision,?
        FROM goals g JOIN remember_projects p ON p.repo=g.repo_root WHERE g.goal_id=?
        AND (p.enabled=1 OR ? OR EXISTS (SELECT 1 FROM remember_events
            WHERE repo=g.repo_root AND kind='goal'))""",
        (json.dumps(facts), gid, bool(prior_use)),
    )


_PENDING = """FROM remember_events e JOIN remember_projects p ON p.repo=e.repo
    LEFT JOIN remember_summaries s ON s.event_id=e.event_id AND s.format=:format
    LEFT JOIN remember_leases l ON l.event_id=e.event_id
    WHERE p.enabled=1 AND (:repo IS NULL OR e.repo=:repo) AND s.event_id IS NULL"""


def _claim(store, params):
    with store._tx() as conn:
        now = time.time()
        token = uuid.uuid4().hex
        batch = conn.execute(
            "SELECT e.* "
            + _PENDING
            + """
            AND (l.deadline IS NULL OR l.deadline<=:now)
            ORDER BY COALESCE(l.failures,0), e.event_id LIMIT :limit""",
            dict(params, now=now),
        ).fetchall()
        conn.executemany(
            """INSERT INTO remember_leases(event_id, token, deadline)
            VALUES(?,?,?) ON CONFLICT(event_id) DO UPDATE SET token=excluded.token,deadline=excluded.deadline""",
            [(e["event_id"], token, now + _LEASE) for e in batch],
        )
    return token, batch


def _summarize(conn, event):
    facts = json.loads(event["facts"])
    # Treat even fields supplied by a legacy, unbound oracle as untrusted.
    for name in ("result_digest", "contract_digest", "base_sha", "candidate_sha"):
        if name in facts and not _SHA.fullmatch(str(facts[name])):
            facts[name] = None
    kind, status = event["kind"], event["status"]
    if kind == "correction":
        disposition = "correction"
    elif status != "verified":
        disposition = "unresolved"
    elif not facts.get("contract_digest") or not facts.get("result_digest"):
        disposition = "unbound"
    elif kind == "goal" or facts["task_kind"] == "final":
        disposition = "acceptance"
    elif not facts["scenario_count"]:
        disposition = "no_scenarios"
    elif facts["task_kind"] != "code" or facts["base_sha"] == facts["candidate_sha"]:
        disposition = "verification_only"
    else:
        disposition = "stage"
    if disposition == "stage":
        task = conn.execute(
            """SELECT subject, description, scenario_ids_json, write_scopes_json
            FROM tasks WHERE goal_id=? AND task_id=?""",
            (event["goal_id"], event["task_id"]),
        ).fetchone()
        if task:
            projection = dict(
                task,
                scenario_ids=json.loads(task["scenario_ids_json"]),
                write_scopes=json.loads(task["write_scopes_json"]),
            )
            facts["method"] = method_for(projection)
            facts["path_types"] = path_types(projection)
    prior = conn.execute(
        """SELECT MAX(event_id) FROM remember_events
        WHERE repo=? AND goal_id=? AND task_id IS ? AND event_id<? AND kind!='correction'""",
        (event["repo"], event["goal_id"], event["task_id"], event["event_id"]),
    ).fetchone()[0]
    return {
        "format": _FORMAT,
        "event_id": event["event_id"],
        "created_at": event["created_at"],
        "goal_id": event["goal_id"],
        "task_id": event["task_id"],
        "revision": event["revision"],
        "kind": kind,
        "status": status,
        "disposition": disposition,
        "previous_event_id": prior,
        "corrects": prior if kind == "correction" else None,
        **facts,
    }


def drain(store, repo=None, limit=64) -> dict:
    """Claim a bounded batch, then compute without holding a delivery writer lock."""
    result = {"processed": 0, "pending": 0, "failed": 0}
    with store._ro() as conn:
        if not _installed(conn):
            return result
    params = {
        "repo": _repo(repo) if repo is not None else None,
        "format": _FORMAT,
        "limit": max(0, int(limit)),
    }
    token, batch = _claim(store, params)
    if not batch:
        with store._ro() as conn:
            result["pending"] = conn.execute(
                "SELECT COUNT(*) " + _PENDING, params
            ).fetchone()[0]
        return result
    completed = {}
    with store._ro() as conn:
        for event in batch:
            try:
                completed[event["event_id"]] = json.dumps(
                    _summarize(conn, event), allow_nan=False
                )
            except Exception:
                # Keep no raw exception message. The same immutable event can be retried.
                result["failed"] += 1
    with store._tx() as conn:
        now = time.time()
        for event in batch:
            eid = event["event_id"]
            if eid not in completed:
                conn.execute(
                    """UPDATE remember_leases SET failures=failures+1,deadline=0,token=NULL
                    WHERE event_id=? AND token=?""",
                    (eid, token),
                )
                continue
            result["processed"] += conn.execute(
                """INSERT INTO remember_summaries
                SELECT event_id,?,? FROM remember_leases
                WHERE event_id=? AND token=? AND deadline>?
                AND EXISTS(SELECT 1 FROM remember_projects WHERE repo=? AND enabled=1)
                ON CONFLICT(event_id,format) DO NOTHING""",
                (_FORMAT, completed[eid], eid, token, now, event["repo"]),
            ).rowcount
            conn.execute(
                "DELETE FROM remember_leases WHERE event_id=? AND token=?", (eid, token)
            )
        result["pending"] = conn.execute(
            "SELECT COUNT(*) " + _PENDING, params
        ).fetchone()[0]
    return result


def history(store, repo) -> list[dict]:
    with store._ro() as conn:
        if not _installed(conn):
            return []
        return [
            json.loads(r[0])
            for r in conn.execute(
                """SELECT s.body FROM remember_events e
            JOIN remember_summaries s ON e.event_id=s.event_id
            WHERE e.repo=? AND s.format=? ORDER BY e.event_id""",
                (_repo(repo), _FORMAT),
            )
        ]


def legacy_summary(result: dict) -> dict:
    """Read one 2.x archive-run or state-finalize result without changing run lessons."""
    clue = {"format": _FORMAT, "disposition": "legacy_unbound", "independent": False}
    if (
        "change_id" in result
        and type(result.get("seq")) is int
        and type(result.get("ok")) is bool
    ):
        sha = str(result.get("archive_commit", ""))
        return {
            **clue,
            "kind": "archive",
            "seq": result["seq"],
            "status": "archived" if result["ok"] else "failed",
            "candidate_sha": sha if _SHA.fullmatch(sha) else None,
        }
    if result.get("final_status") in ("completed", "completed-with-issues"):
        counts = {
            key: result.get(key) for key in ("archived", "failed", "skipped", "total")
        }
        if all(type(v) is int and v >= 0 for v in counts.values()) and (
            counts["archived"] + counts["failed"] + counts["skipped"] == counts["total"]
        ):
            return {
                **clue,
                "kind": "finalize",
                "status": result["final_status"],
                **counts,
            }
    raise ValueError("unrecognized 2.x terminal result")


def _delivery(conn, row, event):
    """Require current, matching full acceptance, including surviving checkpoint ancestry."""
    gid = row["goal_id"]
    final, contract = json.loads(row["final_json"]), json.loads(row["contract_json"])
    facts = json.loads(event["facts"])
    sha = policy.working_sha(conn, gid)
    if (
        facts["attempt_id"] != final["attempt_id"]
        or facts["candidate_sha"] != sha
        or facts["result_digest"] != final["receipt"]["result_digest"]
        or facts["contract_digest"] != contract["contract_digest"]
    ):
        raise ValueError("stale delivery")
    series_store.validate_parent_evidence(
        conn, dict(row, contract=contract, final=final, working_sha=sha)
    )
    head = row["base_sha"]
    chain = {}
    for cp in conn.execute(
        """SELECT c.commit_sha,c.attempt_id,a.base_commit,a.candidate_commit,
            a.status,a.rejection_reason,c.receipt_json,a.oracle_receipt_json
            FROM checkpoints c JOIN attempts a ON c.goal_id=a.goal_id AND c.attempt_id=a.attempt_id
            WHERE c.goal_id=? ORDER BY c.rowid""",
        (gid,),
    ):
        if (
            cp["base_commit"] != head
            or cp["commit_sha"] != cp["candidate_commit"]
            or cp["status"] != "verified"
            or cp["rejection_reason"] is not None
            or cp["receipt_json"] != cp["oracle_receipt_json"]
        ):
            raise ValueError("invalid checkpoint chain")
        head = cp["commit_sha"]
        chain[cp["attempt_id"]] = head
    if head != sha:
        raise ValueError("missing checkpoint")
    return {
        "contract": contract,
        "chain": chain,
        "sha": sha,
        "digest": facts["result_digest"],
        "root": series_store.version_ids(conn, gid)[0],
    }


def _repair(conn, gid, tid, contract, ids, attempt):
    """A retry, timeout or model refusal alone cannot demonstrate a repair."""
    for old in conn.execute(
        """SELECT oracle_receipt_json,candidate_commit FROM attempts
            WHERE goal_id=? AND task_id=? AND status='rejected' AND base_commit=?
            AND candidate_commit != ? AND rowid < (SELECT rowid FROM attempts WHERE attempt_id=?)""",
        (
            gid,
            tid,
            attempt["base_commit"],
            attempt["candidate_commit"],
            attempt["attempt_id"],
        ),
    ):
        try:
            receipt = json.loads(old["oracle_receipt_json"])
            oracle.validate_receipt(
                contract,
                receipt,
                scope="stage",
                candidate_commit=old["candidate_commit"],
                scenario_ids=ids,
            )
            if receipt["passed"] is False:
                return receipt["result_digest"]
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return None


def _source(conn, event, delivery, pair):
    gid, tid = event["goal_id"], event["task_id"]
    facts, contract = json.loads(event["facts"]), delivery["contract"]
    aid = facts["attempt_id"]
    sha = delivery["chain"].get(aid)
    if (
        not sha
        or sha != facts["candidate_sha"]
        or sha == facts["base_sha"]
        or not facts["scenario_count"]
        or facts["contract_digest"] != contract["contract_digest"]
    ):
        return None
    row = conn.execute(
        """SELECT a.attempt_id,a.candidate_commit,a.base_commit,a.oracle_receipt_json,
            t.subject,t.description,t.scenario_ids_json,t.write_scopes_json
            FROM attempts a JOIN tasks t ON t.task_id=a.task_id AND t.goal_id=a.goal_id
            WHERE a.attempt_id=? AND a.goal_id=? AND a.task_id=? AND a.status='verified'
            AND a.rejection_reason IS NULL AND a.no_change=0 AND t.status='verified'
            AND t.revision=? AND t.kind='code'""",
        (aid, gid, tid, event["revision"]),
    ).fetchone()
    if not row or row["base_commit"] != facts["base_sha"]:
        return None
    ids = json.loads(row["scenario_ids_json"])
    task = dict(
        row, scenario_ids=ids, write_scopes=json.loads(row["write_scopes_json"])
    )
    method = method_for(task)
    paths = path_types(task)
    summary = json.loads(event["body"])
    receipt = json.loads(row["oracle_receipt_json"])
    if (
        not ids
        or not method
        or not paths
        or receipt.get("passed") is not True
        or summary.get("method") != method
        or summary.get("path_types") != paths
        or facts["result_digest"] != receipt["result_digest"]
    ):
        return None
    oracle.validate_receipt(
        contract, receipt, scope="stage", candidate_commit=sha, scenario_ids=ids
    )
    prior = _repair(conn, gid, tid, contract, ids, row)
    action = "verified-repair" if prior else "verified-change"
    if pair and pair["base_sha"] != row["base_commit"]:
        pair = None
    if pair:
        action = "verified-comparison"
    return {
        "source_id": policy.digest([event["repo"], delivery["root"], tid]),
        "goal_id": gid,
        "task_id": tid,
        "attempt_id": aid,
        "method": method,
        "action": action,
        "candidate_sha": sha,
        "delivery_sha": delivery["sha"],
        "role": "worker",
        "path_types": paths,
        "paired": bool(pair),
        "evidence_digest": policy.digest(
            [
                facts["contract_digest"],
                aid,
                facts["result_digest"],
                prior,
                delivery["digest"],
                pair,
                method,
                paths,
            ]
        ),
    }


def sources(conn, repo) -> list[dict]:
    """Re-read the proof in the caller's transaction. Never trust a summarized verdict."""
    if not enabled(conn, repo):
        return []
    root = _repo(repo)
    goals, blocked, vetoes, comparisons, stages = {}, set(), set(), [], []
    for e in conn.execute(
        """SELECT e.*,s.body,s.event_id IS NOT NULL AS ready FROM remember_events e
            LEFT JOIN remember_summaries s ON e.event_id=s.event_id AND s.format=?
            WHERE repo=? ORDER BY e.event_id""",
        (_FORMAT, root),
    ):
        gid = e["goal_id"]
        if e["kind"] == "goal" and e["status"] == "verified" and e["ready"]:
            goals[gid] = e
        elif e["kind"] == "task" and e["status"] == "verified" and e["ready"]:
            stages.append(e)
        elif e["kind"] == "correction":
            if e["status"] == "revoked":
                goals.pop(gid, None)
            elif e["status"] == "vetoed":
                vetoes.add(gid)
            elif e["status"] == "challenged":
                facts = json.loads(e["facts"])
                if facts["fixed"] or facts["still_failing"]:
                    blocked.add(facts["base_sha"])
                if not facts["candidate_passed"]:
                    blocked.add(facts["candidate_sha"])
                elif facts["fixed"] and not facts["regressed"] and e["ready"]:
                    comparisons.append((gid, facts))
    valid = {}
    for gid, event in goals.items():
        if gid in vetoes:
            continue
        row = conn.execute(
            """SELECT * FROM goals WHERE goal_id=? AND repo_root=?
            AND phase='verified' AND final_json IS NOT NULL AND contract_json IS NOT NULL""",
            (gid, root),
        ).fetchone()
        if row:
            try:
                valid[gid] = _delivery(conn, row, event)
            except (StoreError, AttributeError, KeyError, TypeError, ValueError):
                continue
    pairs = {}
    for gid, facts in comparisons:
        original = valid.get(gid)
        if (
            original
            and original["sha"] == facts["base_sha"]
            and original["contract"]["contract_digest"] == facts["contract_digest"]
            and facts["candidate_sha"] != facts["base_sha"]
            and facts["scenario_count"]
        ):
            pairs[facts["candidate_sha"]] = dict(
                facts, original_result=original["digest"]
            )
    accepted, seen = [], set()
    for event in stages:
        delivery = valid.get(event["goal_id"])
        if not delivery or delivery["sha"] in blocked:
            continue
        sha = delivery["chain"].get(json.loads(event["facts"])["attempt_id"])
        if not sha or sha in blocked or sha in seen:
            continue
        try:
            item = _source(
                conn,
                event,
                delivery,
                pairs.get(sha) if sha == delivery["sha"] else None,
            )
        except (StoreError, AttributeError, KeyError, TypeError, ValueError):
            continue
        if item:
            accepted.append(item)
            seen.add(sha)
    return accepted
