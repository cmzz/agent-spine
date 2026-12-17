"""Project-local learning. Only the independent trial runner can activate a candidate."""

from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path

from . import contracts, remember, router, skill_trial

# Compose instructions from verified categories only. No logs, private prompts or
# model output are copied into instructions for another worker.
_METHODS = {
    "recovery": (
        "Recover interrupted work",
        "Trace the last durable checkpoint and identify the first unconfirmed effect.",
        "Check its receipt before replay. Reproduce a crash between effect and receipt, "
        "then restart and check that the effect happens once.",
    ),
    "migration": (
        "Migrate an existing contract",
        "Inventory current readers and writers. Capture the old state before changing it.",
        "Exercise upgrade, second startup, and rollback on a copy. Compare readers on the same fixtures.",
    ),
    "regression": (
        "Reproduce a regression",
        "Minimize a failing example against the original behavior.",
        "Keep the failing input, add a nearby valid control, and replay both on the change.",
    ),
    "scoped-change": (
        "Verify a bounded change",
        "Map each required behavior to an allowed path and a reproducible check.",
        "Validate the smallest change and replay unaffected checks on the same revision.",
    ),
}
_MOVES = {
    "verified-change": "Check the original requirement on a clean revision.",
    "verified-repair": "Reproduce the earlier rejection, isolate the corrective change, and replay it.",
    "verified-comparison": "Run identical independent checks before and after the fix. Keep counterexamples.",
}
DAY = 86400
_TABLES = (
    """CREATE TABLE IF NOT EXISTS learn_matches(
    project TEXT, goal TEXT, task TEXT, role TEXT, config TEXT, method TEXT, reason TEXT, skill TEXT,
    seen REAL, PRIMARY KEY(project,goal,task,role,config,reason))""",
    """CREATE TABLE IF NOT EXISTS learn_policy(
        project TEXT PRIMARY KEY, config TEXT NOT NULL, role TEXT NOT NULL,
        total REAL NOT NULL, daily REAL NOT NULL, per_skill REAL NOT NULL,
        enabled INTEGER NOT NULL, version INTEGER NOT NULL DEFAULT 1)""",
    """CREATE TABLE IF NOT EXISTS learn_skills(
        project TEXT, id TEXT, family TEXT, payload TEXT, state TEXT, parent TEXT,
        created REAL, activated REAL, reason TEXT, PRIMARY KEY(project,id))""",
    """CREATE UNIQUE INDEX IF NOT EXISTS learn_active ON learn_skills(project,family)
       WHERE state='active'""",
    """CREATE TABLE IF NOT EXISTS learn_trials(
        project TEXT, digest TEXT, skill TEXT, status TEXT, reserved REAL, actual REAL,
        started REAL, expires REAL, result TEXT, PRIMARY KEY(project,digest))""",
    """CREATE TABLE IF NOT EXISTS learn_uses(
        project TEXT, dispatch TEXT, skill TEXT, role TEXT, goal TEXT, task TEXT,
        config TEXT, prompt_sha TEXT, phase TEXT, outcome TEXT, cost REAL, created REAL,
        PRIMARY KEY(project,dispatch))""",
)


def _money(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid_learning_budget")
    return float(value)


def _policy(conn, project):
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='learn_policy'"
    ).fetchone():
        return None
    row = conn.execute(
        "SELECT * FROM learn_policy WHERE project=?", (project,)
    ).fetchone()
    if row and row["version"] != 1:
        raise ValueError("learning_version")
    return row


def configure(
    store, repo, *, profile, role="worker", total=0, daily=None, per_skill=None
):
    repo = str(Path(repo).resolve())
    if role not in ("worker", "planner") or profile.adapter == "handoff":
        raise ValueError("unsupported_learning_role_or_adapter")
    total = _money(total)
    daily = total if daily is None else _money(daily)
    per_skill = daily if per_skill is None else _money(per_skill)
    config = router.profile_fingerprint(profile)
    remember.configure(store, repo, True)
    with store._tx() as conn:
        for statement in _TABLES:
            conn.execute(statement)
        _policy(conn, repo)
        # A new grant cannot revive any work authorized under an earlier one.
        _revoke_running(conn, repo)
        conn.execute(
            """INSERT INTO learn_policy(project,config,role,total,daily,per_skill,enabled)
            VALUES(?,?,?,?,?,?,1) ON CONFLICT(project) DO UPDATE SET
            config=excluded.config,role=excluded.role,total=excluded.total,
            daily=excluded.daily,per_skill=excluded.per_skill,enabled=1""",
            (repo, config, role, total, daily, per_skill),
        )
    return {"project": repo, "config": config, "role": role, "enabled": True}


def _active(conn, repo):
    p = _policy(conn, repo)
    return p if p and p["enabled"] and remember.enabled(conn, repo) else None


def _set(conn, repo, skill, state, reason):
    conn.execute(
        "UPDATE learn_skills SET state=?,reason=? WHERE project=? AND id=?",
        (state, reason, repo, skill),
    )


def _build(repo, policy, method, examples, *, rebased=False):
    label, first, second = _METHODS[method]
    role, config = policy["role"], policy["config"]
    family = contracts.digest([method, role, config])
    actions = sorted({e["action"] for e in examples})
    body = (
        "\n".join(
            [
                "---",
                f"name: spine-{method}",
                f"description: {label} for a {role} in this project.",
                "---",
                f"# {label}",
                f"Apply only to {method} work in the verified scope.",
                "Skip read-only investigations, conflicting instructions and ambiguous requirements.",
                "1. " + first,
                "2. " + second,
                *[f"{i}. {_MOVES[a]}" for i, a in enumerate(actions, 3)],
                "Record independent results and uncertainty. Stop if the required authority or evidence is missing.",
            ]
        )
        + "\n"
    )
    payload = {
        "project": repo,
        "config": config,
        "role": role,
        "method": method,
        "family": family,
        "body": body,
        "actions": actions,
    }
    data = {
        **payload,
        "id": contracts.digest(payload),
        "sources": sorted(
            {
                str(e[k])
                for e in examples
                for k in (
                    "source_id",
                    "goal_id",
                    "task_id",
                    "candidate_sha",
                    "delivery_sha",
                )
                if e.get(k)
            }
        ),
        "evidence": sorted({e["evidence_digest"] for e in examples}),
        "examples": sorted({e["source_id"] for e in examples}),
    }
    if rebased:
        data["evidence_batch"] = contracts.digest(data["evidence"])
        data["id"] = contracts.digest([data["id"], data["evidence_batch"]])
    return data


def _read(row):
    payload = json.loads(row["payload"])
    p = {
        k: payload[k]
        for k in ("project", "config", "role", "method", "family", "body", "actions")
    }
    key = contracts.digest(p)
    if "evidence_batch" in payload:
        key = contracts.digest([key, contracts.digest(payload["evidence"])])
    if (
        key != row["id"]
        or payload["id"] != row["id"]
        or row["family"] != p["family"]
        or row["project"] != p["project"]
    ):
        raise ValueError("learning_content_drift")
    return payload


def _row(conn, repo, skill):
    row = conn.execute(
        "SELECT * FROM learn_skills WHERE project=? AND id=?", (repo, skill)
    ).fetchone()
    if row is None:
        raise ValueError("unknown_learning_candidate")
    return row


def _fallback(conn, repo, row, reason):
    _set(conn, repo, row["id"], "disabled", reason)
    parent = row["parent"]
    seen = {row["id"]}
    while parent and parent not in seen:
        seen.add(parent)
        prior = _row(conn, repo, parent)
        if prior["family"] != row["family"]:
            break
        if (
            prior["state"] == "retired"
            and _valid(prior, _examples(conn, repo))
            and not _retire_reason(conn, repo, prior)
        ):
            _set(conn, repo, parent, "active", "rollback")
            break
        parent = prior["parent"]


def _revoke_running(conn, repo):
    conn.execute(
        """UPDATE learn_trials SET status='revoked'
        WHERE project=? AND status='running'""",
        (repo,),
    )


def stop(store, repo, skill=None):
    with store._tx() as conn:
        if not _policy(conn, repo):
            return
        if skill:
            row = _row(conn, repo, skill)
            if row["state"] == "active":
                _fallback(conn, repo, row, "manual")
            else:
                _set(conn, repo, skill, "disabled", "manual")
        else:
            _revoke_running(conn, repo)
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='learn_queue'"
            ).fetchone():
                conn.execute(
                    "UPDATE learn_queue SET state='revoked' WHERE project=? AND state='waiting'",
                    (repo,),
                )
            conn.execute("UPDATE learn_policy SET enabled=0 WHERE project=?", (repo,))
    if not skill:
        remember.configure(store, repo, False)


def _examples(conn, repo):
    used = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT goal FROM learn_uses WHERE project=? AND phase IN ('loaded','uncertain','matched','offered')",
            (repo,),
        )
    }
    return [
        s
        for s in remember.sources(conn, repo)
        if s.get("goal_id") not in used
        and s.get("method") in _METHODS
        and s.get("action") in _MOVES
    ]


def _eligible(examples):
    return len({e["source_id"] for e in examples}) >= 2 or any(
        e.get("paired") is True for e in examples
    )


def _valid(row, examples):
    try:
        skill = _read(row)
        bound = [
            e
            for e in examples
            if e["method"] == skill["method"]
            and e["evidence_digest"] in skill["evidence"]
        ]
        # Reconstruct the candidate from independent facts. Editing any field
        # or removing an attributed receipt invalidates the entire version.
        return (
            _eligible(bound)
            and _build(
                row["project"],
                skill,
                skill["method"],
                bound,
                rebased="evidence_batch" in skill,
            )
            == skill
        )
    except (ValueError, KeyError, TypeError):
        return False


def _counterexample(conn, repo, goal):
    # A comparison can test another proposed replacement. Check the exact
    # delivered SHA, plus explicit revocations and vetoes.
    if conn.execute(
        """SELECT 1 FROM remember_events WHERE repo=? AND goal_id=?
                AND status IN ('vetoed','revoked')""",
        (repo, goal),
    ).fetchone():
        return True
    delivered = {
        r[0]
        for r in conn.execute(
            """SELECT json_extract(facts,'$.candidate_sha')
           FROM remember_events WHERE repo=? AND goal_id=? AND kind='goal' AND status='verified'
           UNION SELECT json_extract(final_json,'$.receipt.candidate_commit')
           FROM goals WHERE repo_root=? AND goal_id=? AND phase='verified' AND json_valid(final_json)""",
            (repo, goal, repo, goal),
        )
        if r[0]
    }
    if not delivered:
        return False
    for event in conn.execute(
        """SELECT status,facts FROM remember_events
        WHERE repo=? AND kind='correction' AND status='challenged'""",
        (repo,),
    ):
        facts = json.loads(event["facts"])
        if event["status"] == "challenged" and (
            (
                facts.get("candidate_sha") in delivered
                and not facts.get("candidate_passed")
            )
            or (
                facts.get("base_sha") in delivered
                and (facts.get("fixed") or facts.get("still_failing"))
            )
        ):
            return True
    return False


def _retire_reason(conn, repo, row):
    uses = conn.execute(
        """SELECT u.goal,u.outcome,u.created,a.status FROM learn_uses u
        LEFT JOIN attempts a ON a.attempt_id=u.dispatch
        WHERE u.project=? AND u.skill=? AND u.phase='loaded'
        ORDER BY u.created DESC,u.rowid DESC""",
        (repo, row["id"]),
    ).fetchall()
    if any(_counterexample(conn, repo, g) for g in {u["goal"] for u in uses}):
        return "counterexample"
    if len(uses) >= 2 and all(
        u["status"] in ("timed_out", "rejected", "failed") or u["outcome"] == "failed"
        for u in uses[:2]
    ):
        return "consecutive_failures"
    if (
        not row["activated"]
        or time.time() - (uses[0]["created"] if uses else row["activated"]) > 30 * DAY
    ):
        return "idle"
    if not conn.execute(
        """SELECT 1 FROM learn_trials WHERE project=? AND skill=?
           AND status='settled' AND actual IS NOT NULL AND actual<=reserved
           AND json_extract(result,'$.passed')=1 AND json_extract(result,'$.mode')='trusted'
           AND json_extract(result,'$.digest')=digest""",
        (repo, row["id"]),
    ).fetchone():
        return "missing_trial"
    return None


def _usable(conn, repo, row):
    return (
        row is not None
        and row["state"] == "active"
        and _valid(row, _examples(conn, repo))
        and not _retire_reason(conn, repo, row)
    )


def _audit(conn, repo, examples):
    rows = conn.execute(
        """SELECT * FROM learn_skills WHERE project=? AND state IN
        ('active','retired','candidate') ORDER BY state='active'""",
        (repo,),
    ).fetchall()
    for row in rows:
        state = row["state"]
        reason = None
        if not _valid(row, examples):
            reason = "evidence_or_content_changed"
        elif state == "candidate" and time.time() - row["created"] > 14 * DAY:
            reason = "expired_candidate"
        elif state in ("active", "retired"):
            reason = _retire_reason(conn, repo, row)
        if reason:
            if state == "active":
                _fallback(conn, repo, row, reason)
            else:
                _set(conn, repo, row["id"], "disabled", reason)


def _current(conn, repo, family):
    return conn.execute(
        "SELECT * FROM learn_skills WHERE project=? AND family=? AND state='active'",
        (repo, family),
    ).fetchone()


def _refresh(conn, repo, policy):
    conn.execute(
        """UPDATE learn_trials SET status='unknown'
        WHERE project=? AND status='running' AND expires<=?""",
        (repo, time.time()),
    )
    conn.execute(
        """UPDATE learn_uses SET
        outcome=CASE (SELECT a.status FROM attempts a WHERE a.attempt_id=dispatch)
        WHEN 'verified' THEN 'verified' WHEN 'rejected' THEN 'failed'
        WHEN 'timed_out' THEN 'failed' WHEN 'failed' THEN 'failed' ELSE 'unknown' END,
        cost=(SELECT CASE WHEN a.usage_source!='reserved' THEN a.actual_usd END
              FROM attempts a WHERE a.attempt_id=dispatch)
        WHERE project=? AND role='worker' AND phase='loaded'""",
        (repo,),
    )
    for use in conn.execute(
        """SELECT DISTINCT goal FROM learn_uses WHERE project=?
                            AND phase='loaded'""",
        (repo,),
    ).fetchall():
        if _counterexample(conn, repo, use["goal"]):
            conn.execute(
                """UPDATE learn_uses SET outcome='counterexample'
             WHERE project=? AND goal=? AND phase='loaded'""",
                (repo, use["goal"]),
            )
    examples = _examples(conn, repo)
    _audit(conn, repo, examples)
    created = []
    for method in _METHODS:
        rows = [s for s in examples if s["method"] == method]
        if not _eligible(rows):
            continue
        data = _build(repo, policy, method, rows)
        # Keep equal content bound to its original trial. Only a new
        # independently eligible batch after retraction can be tested anew.
        versions = conn.execute(
            "SELECT * FROM learn_skills WHERE project=? AND family=? ORDER BY created DESC,rowid DESC",
            (repo, data["family"]),
        )
        for version in versions:
            try:
                prior = _read(version)
            except (ValueError, KeyError, TypeError):
                if version["id"] == data["id"]:
                    data = None
                    break
                continue
            if prior["body"] != data["body"]:
                continue
            if version["reason"] != "evidence_or_content_changed" or set(
                prior["evidence"]
            ) <= set(data["evidence"]):
                data = None
            else:
                data = _build(repo, policy, method, rows, rebased=True)
            break
        if not data:
            continue
        old = _current(conn, repo, data["family"])
        cursor = conn.execute(
            """INSERT OR IGNORE INTO learn_skills VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                repo,
                data["id"],
                data["family"],
                json.dumps(data, sort_keys=True),
                "candidate",
                old["id"] if old else None,
                time.time(),
                None,
                "awaiting_trial",
            ),
        )
        if cursor.rowcount:
            created.append(data["id"])
    return created


def drain(store, repo=None):
    result = remember.drain(store, repo)
    result["created"] = []
    with store._ro() as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='learn_policy'"
        ).fetchone():
            return result
        projects = [
            r[0]
            for r in conn.execute("SELECT project FROM learn_policy WHERE enabled=1")
            if repo is None or r[0] == repo
        ]
    for project in projects:
        with store._tx() as conn:
            p = _active(conn, project)
            if p:
                result["created"].extend(_refresh(conn, project, p))
    return result


def status(store, repo):
    from . import learn_queue

    with store._ro() as conn:
        p = _policy(conn, repo)
        if not p:
            return {"enabled": False, "candidates": []}
        skills = [
            dict(r)
            for r in conn.execute(
                "SELECT id,state,parent,created,activated,reason FROM learn_skills WHERE project=?",
                (repo,),
            )
        ]
        trials = [
            dict(r)
            for r in conn.execute(
                """SELECT digest,skill,status,reserved,actual,started,expires,
                json_extract(result,'$.reason') AS reason,
                json_extract(result,'$.metric') AS metric,
                json_extract(result,'$.passed') AS passed FROM learn_trials WHERE project=?""",
                (repo,),
            )
        ]
        uses = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM learn_uses WHERE project=? ORDER BY created DESC LIMIT 100",
                (repo,),
            )
        ]
        totals = conn.execute(
            """SELECT TOTAL(cost),count(*) FILTER (WHERE cost IS NULL)
                 FROM learn_uses WHERE project=? AND phase NOT IN ('not_sent','offered')""",
            (repo,),
        ).fetchone()
        matches = []
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='learn_matches'"
        ).fetchone():
            matches = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM learn_matches WHERE project=? ORDER BY seen DESC LIMIT 100",
                    (repo,),
                )
            ]
        return {
            **dict(p),
            "matches": matches,
            "enabled": bool(_active(conn, repo)),
            "candidates": skills,
            "queue": learn_queue.pending(conn, repo),
            "pending_events": conn.execute(
                "SELECT COUNT(*) " + remember._PENDING,
                {"repo": repo, "format": remember._FORMAT},
            ).fetchone()[0],
            "trials": trials,
            "uses": uses,
            "used_usd": sum(r["actual"] or 0 for r in trials),
            "held_usd": sum(r["reserved"] for r in trials if r["actual"] is None),
            "behavior": "unknown",
            "observed_dispatch_usd": totals[0],
            "observed_unsettled": totals[1],
        }


def describe(store, repo, skill):
    with store._ro() as conn:
        row = _row(conn, repo, skill)
        data = _read(row)
        related = [
            s["source_id"]
            for s in _examples(conn, repo)
            if s["method"] == data["method"] and s["action"] in data["actions"]
        ]
        return {
            "related_sources": sorted(set(related)),
            **data,
            "state": row["state"],
            "reason": row["reason"],
            "filename": "SKILL.md",
        }


def _matches(skill, task, role, config):
    return (
        skill["role"] == role
        and skill["config"] == config
        and skill["method"] == remember.method_for(task)
    )


def _verified_candidate(conn, repo, skill):
    policy = _active(conn, repo)
    if not policy:
        raise ValueError("learning_disabled")
    row = _row(conn, repo, skill)
    candidate = _read(row)
    current = _current(conn, repo, row["family"])
    if (
        row["state"] != "candidate"
        or (current["id"] if current else None) != row["parent"]
        or policy["config"] != candidate["config"]
        or policy["role"] != candidate["role"]
        or time.time() - row["created"] > 14 * DAY
    ):
        raise ValueError("stale_candidate")
    facts = _examples(conn, repo)
    if not _valid(row, facts) or (current and not _usable(conn, repo, current)):
        raise ValueError("learning_evidence_changed")
    originals = set()
    for example in facts:
        if example["evidence_digest"] in candidate["evidence"]:
            task = conn.execute(
                "SELECT subject, description FROM tasks WHERE task_id=? AND goal_id=?",
                (example["task_id"], example["goal_id"]),
            ).fetchone()
            if task:
                originals.update(s for s in task if s.strip())
    candidate["source_tasks"] = sorted(originals)
    return policy, row, candidate, _read(current)["body"] if current else ""


def reserve(conn, repo, p, skill, preview):
    now = time.time()
    amount = _money(preview["max_usd"])
    if amount <= 0:
        raise ValueError("missing_trial_reservation")
    day = int(now // DAY) * DAY
    total = daily = per_skill = 0
    holdouts = set(preview["holdouts"] + preview["case_ids"])
    for r in conn.execute("SELECT * FROM learn_trials WHERE project=?", (repo,)):
        if r["actual"] is None:
            raise ValueError("learning_reconciliation_required")
        result = json.loads(r["result"])
        if (
            r["skill"] == skill
            and preview["mode"] == "trusted"
            and result.get("mode") == "trusted"
        ):
            raise ValueError("candidate_trial_closed")
        if holdouts.intersection(
            result.get("holdouts", []) + result.get("case_ids", [])
        ):
            raise ValueError("holdout_reuse")
        total += r["actual"]
        if r["started"] >= day:
            daily += r["actual"]
        if r["skill"] == skill:
            per_skill += r["actual"]
    for col, spent in (("total", total), ("daily", daily), ("per_skill", per_skill)):
        if amount + spent > p[col] + 1e-9:
            raise ValueError("insufficient_learning_budget")
    lease = preview["attempts"] * (3 * preview["timeout_s"] + 5) + 60
    conn.execute(
        "INSERT INTO learn_trials VALUES (?,?,?,'running',?,NULL,?,?,?)",
        (repo, preview["digest"], skill, amount, now, now + lease, json.dumps(preview)),
    )


def trial(store, repo, skill, suite, expect_digest=None, *, consent=None):
    with store._ro() as conn:
        _, row, c, baseline = _verified_candidate(conn, repo, skill)

    def route(text):
        task = text if isinstance(text, dict) else {"description": text}
        return _matches(c, task, c["role"], c["config"])

    args = dict(
        suite=suite, repo_root=repo, candidate=c, route=route, baseline=baseline
    )
    preview = skill_trial.prepare(**args)
    if not expect_digest:
        return preview
    if preview["digest"] != expect_digest or preview["reason"] != "ready":
        raise ValueError("trial_not_confirmed_or_routing_failed")
    with store._tx() as conn:
        p, _, again, old = _verified_candidate(conn, repo, skill)
        if again != c or baseline != old:
            raise ValueError("trial_source_drift")
        if consent is not None:
            from . import learn_queue

            learn_queue.claim(conn, repo, consent, c, suite, preview)
        reserve(conn, repo, p, skill, preview)

    def live(conn):
        entry = conn.execute(
            "SELECT status, expires FROM learn_trials WHERE project=? AND digest=?",
            (repo, expect_digest),
        ).fetchone()
        if not entry or entry[0] != "running" or entry[1] <= time.time():
            return False
        try:
            _, _, new, prior = _verified_candidate(conn, repo, skill)
            return new == c and prior == baseline
        except ValueError:
            return False

    def can_continue():
        with store._ro() as conn:
            if consent is not None and learn_queue.busy(conn, repo):
                return False
            return live(conn)

    try:
        outcome = skill_trial.run(
            expect_digest=expect_digest, can_continue=can_continue, **args
        )
        actual = outcome["total_usd"]
        if actual is not None:
            actual = _money(actual)
    except Exception:
        outcome = {
            **preview,
            "passed": False,
            "reason": "trial_interrupted",
            "total_usd": None,
        }
        actual = None
    with store._tx() as conn:
        # Keep the registered plan with the result, even for partial receipts.
        outcome = {**preview, **outcome}
        if outcome["passed"]:
            if not (
                preview["mode"] == "trusted"
                and actual is not None
                and actual <= preview["max_usd"]
                and outcome["digest"] == expect_digest
                and live(conn)
            ):
                outcome.update(passed=False, reason="trial_invalidated")
            else:
                if row["parent"]:
                    _set(conn, repo, row["parent"], "retired", "replaced")
                _set(conn, repo, skill, "active", "independent_gain")
                conn.execute(
                    "UPDATE learn_skills SET activated=? WHERE project=? AND id=?",
                    (time.time(), repo, skill),
                )
        conn.execute(
            """UPDATE learn_trials SET status=?,actual=?,result=?
            WHERE project=? AND digest=? AND actual IS NULL""",
            (
                "unknown" if actual is None else "settled",
                actual,
                json.dumps(outcome, allow_nan=False),
                repo,
                expect_digest,
            ),
        )
    return outcome


def selection(store, goal, task, profile, role):
    """Freeze before reservation. Never match on a previous worker's session."""
    repo = str(goal["repo_root"])
    with store._ro() as conn:
        if not _active(conn, repo):
            return None
    config = router.profile_fingerprint(profile)
    method = remember.method_for(task)
    chosen = None
    with store._tx() as conn:
        p = _active(conn, repo)
        if not p:
            return None
        if role not in ("worker", "planner") or p["role"] != role:
            reason = "role_mismatch"
        elif profile.adapter == "handoff" or config != p["config"]:
            reason = "unverified_profile"
        elif not method:
            reason = "excluded_or_ambiguous"
        else:
            row = _current(conn, repo, contracts.digest([method, role, config]))
            if _usable(conn, repo, row):
                chosen = row["id"]
                reason = "matched"
            else:
                reason = "no_eligible_version"
        conn.execute(_TABLES[0])
        conn.execute(
            """INSERT OR REPLACE INTO learn_matches VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                repo,
                goal["goal_id"],
                task.get("task_id") or "",
                role,
                config,
                method,
                reason,
                chosen,
                time.time(),
            ),
        )
    return chosen


def initial_plan(store, repo, gid, profile):
    """Advisory material for a registered first planner. Offering is not dispatch."""
    goal = store.get_goal(gid)
    if repo != goal["repo_root"] or not goal.get("contract"):
        return {"reason": "unbound_goal"}
    bound = goal.get("planner_profile") or goal["generator_profile"]
    roles = goal["contract"].get("policy", {}).get("roles", {})
    expected = (
        roles.get("planner", {}).get("fingerprint")
        if goal.get("planner_profile")
        else goal.get("profile_hash")
    )
    cfg = router.profile_fingerprint(profile)
    if profile.name != bound or cfg != expected:
        return {"reason": "unverified_planner"}
    task = {"subject": goal["title"], "description": goal["objective"]}
    key = selection(store, goal, task, profile, "planner")
    if not key:
        return {"reason": "no_eligible_version"}
    with store._tx() as conn:
        p = _active(conn, repo)
        current = conn.execute(
            "SELECT revision,start_key FROM goals WHERE goal_id=? AND repo_root=?",
            (gid, repo),
        ).fetchone()
        skill = _row(conn, repo, key)
        if (
            not p
            or p["role"] != "planner"
            or p["config"] != cfg
            or not current
            or current["revision"] != goal["revision"]
            or current["start_key"]
            or not _usable(conn, repo, skill)
        ):
            return {"reason": "stale_plan"}
        body = _read(skill)["body"]
        conn.execute(
            """INSERT OR IGNORE INTO learn_uses VALUES
            (?,?,?,'planner',?,NULL,?,?,'offered','unknown',NULL,?)""",
            (
                repo,
                "plan-" + contracts.digest([gid, key, goal["revision"]]),
                key,
                gid,
                cfg,
                hashlib.sha256(body.encode()).hexdigest(),
                time.time(),
            ),
        )
        return {"reason": "offered", "body": body, "skill": key, "behavior": "unknown"}


def inject(store, goal, task, profile, role, dispatch, prompt, frozen):
    """Recheck immediately before dispatch. A different candidate needs a fresh job."""
    if not frozen or not dispatch:
        return prompt
    repo = str(goal["repo_root"])
    with store._tx() as conn:
        policy = _active(conn, repo)
        if not policy or policy["role"] != role or profile.adapter == "handoff":
            return prompt
        row = _row(conn, repo, frozen)
        if not _usable(conn, repo, row):
            return prompt
        data = _read(row)
        config = router.profile_fingerprint(profile)
        if config != policy["config"] or not _matches(data, task, role, config):
            return prompt
        if data["body"] in prompt:
            return prompt
        enriched = skill_trial.render_prompt(prompt, data["body"])
        event = conn.execute(
            """INSERT OR IGNORE INTO learn_uses
            VALUES (?,?,?,?,?,?,?,?,'matched','unknown',NULL,?)""",
            (
                repo,
                dispatch,
                frozen,
                role,
                goal["goal_id"],
                task.get("task_id"),
                config,
                hashlib.sha256(enriched.encode()).hexdigest(),
                time.time(),
            ),
        )
        return enriched if event.rowcount else prompt


def observe(store, repo, dispatch, result):
    if not dispatch:
        return
    with store._tx() as conn:
        uncertain = getattr(result, "uncertain", False)
        phase = (
            "uncertain"
            if uncertain
            else ("loaded" if result.dispatched else "not_sent")
        )
        conn.execute(
            """UPDATE learn_uses SET phase=?,cost=? WHERE project=? AND dispatch=?""",
            (phase, result.actual_usd, repo, dispatch),
        )


def optional(fn, *args, default=None):
    """Learning failures may suppress a hint but cannot reject a delivery."""
    try:
        return fn(*args)
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            "learning skipped operation=%s", fn.__name__
        )
        return default


def reconcile(store, repo, digest, actual):
    """Only settle an abandoned reservation. A manual payment cannot promote."""
    cost = _money(actual)
    with store._tx() as conn:
        row = conn.execute(
            """SELECT * FROM learn_trials WHERE project=? AND digest=?""",
            (repo, digest),
        ).fetchone()
        if (
            not row
            or row["actual"] is not None
            or (
                row["status"] in ("running", "revoked") and row["expires"] > time.time()
            )
        ):
            raise ValueError("not_reconcilable")
        conn.execute(
            "UPDATE learn_trials SET status='reconciled',actual=? WHERE project=? AND digest=?",
            (cost, repo, digest),
        )
    return {"reconciled": digest, "actual": cost, "passed": False}


def history(store, repo):
    """Explain current eligibility without rewriting the original summary."""
    events = remember.history(store, repo)
    with store._ro() as conn:
        if not _active(conn, repo):
            return events
        facts = _examples(conn, repo)
        verified = {s["attempt_id"]: s for s in facts if s.get("attempt_id")}
        candidates = [
            _read(r)
            for r in conn.execute(
                "SELECT * FROM learn_skills WHERE project=? AND state IN ('candidate','active')",
                (repo,),
            )
            if _valid(r, facts)
        ]
    for e in events:
        action = "record_only"
        if e["disposition"] == "correction":
            action = "recheck_evidence"
        elif e["disposition"] == "stage":
            src = verified.get(e.get("attempt_id"))
            if not src:
                action = "insufficient_evidence"
            elif any(src["source_id"] in c["examples"] for c in candidates):
                action = "candidate_source"
            elif any(
                src["method"] == c["method"] and src["action"] in c["actions"]
                for c in candidates
            ):
                action = "related_source"
            else:
                action = (
                    "suggest_regression"
                    if e.get("rejected_attempts")
                    else "retain_example"
                )
        elif e["disposition"] == "unresolved" and e.get("failure") == "rejected":
            action = "suggest_regression"
        e["current_action"] = action
    return events
