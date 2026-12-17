"""Host-specific authorization and audit. Scheduling remains with the daemon."""

from __future__ import annotations

import math
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

from . import contracts, router
from .store import ConflictError, NotFoundError, SpineStore

HOSTS = ("cli", "codex", "claude", "agy", "kimi")


class HostStore(SpineStore):
    """Attach the caller to events and check the observed revision inside the writer lock."""

    def __init__(self, path, host, *, approval_id=None, revision=None):
        self.host = host
        self.parent_revision = None
        self.approval_id = approval_id
        self.expected_revision = revision
        super().__init__(path)

    def _append_event(self, conn, goal_id, kind, payload):
        super()._append_event(conn, goal_id, kind, {**payload, "host": self.host})

    @contextmanager
    def _tx(self):
        with super()._tx() as conn:
            if self.parent_revision:
                gid, revision = self.parent_revision
                if not conn.execute(
                    "SELECT 1 FROM goals WHERE goal_id=? AND revision=?",
                    (gid, revision),
                ).fetchone():
                    raise ConflictError("parent revision changed")
            if self.approval_id:
                row = conn.execute(
                    """SELECT g.revision, a.status, g.contract_json FROM goals g
                    JOIN human_approvals a ON g.goal_id=a.goal_id WHERE a.approval_id=?""",
                    (self.approval_id,),
                ).fetchone()
                if not row:
                    raise NotFoundError("approval not found")
                if row["status"] != "pending":
                    raise ConflictError(f"approval already decided ({row['status']})")
                if self.expected_revision is None and (
                    row["contract_json"] or self.host != "cli"
                ):
                    raise ConflictError("approval requires --revision from goal show")
                if (
                    self.expected_revision is not None
                    and self.expected_revision != row["revision"]
                ):
                    raise ConflictError("stale approval revision")
            yield conn

    def viewed(self, goal_id, operation):
        if self.host != "cli":
            with self._tx() as conn:
                self._append_event(
                    conn, goal_id, "host.viewed", {"operation": operation}
                )


def resolve_defaults(args, root: Path, parent: dict | None):
    """Only supported goal options can be prefilled, never IDs, approvals or implicit soft spend."""
    config = root / ".npc" / "v3-router.toml"
    data = tomllib.loads(config.read_text()) if config.is_file() else {}
    project = {**data.get("goal", {}), **data.get("changes", {}).get(args.change, {})}
    inherited = {
        "generator": "generator_profile",
        "verifier": "verifier_profile",
        "planner": "planner_profile",
        "verifier_review": "verifier_review_mode",
        "max_no_progress": "max_no_progress_rounds",
        "total_budget_usd": "total_budget_usd",
        "daily_budget_usd": "daily_budget_usd",
        "max_rounds": "max_rounds",
    }
    defaults = {
        "generator": "deepseek",
        "verifier": "codex",
        "planner": None,
        "verifier_review": "off",
        "base_branch": "main",
        "metric_direction": "higher",
        "target_metric": None,
        "total_budget_usd": 50.0,
        "daily_budget_usd": 15.0,
        "max_rounds": 100,
        "max_no_progress": 5,
        "protected_path": [],
        "write_scope": [],
        "oracle_cmd": None,
        "holdout_dir": None,
        "title": args.change,
        "objective": f"Implement and verify {args.change}" if args.change else None,
    }
    for key, default in defaults.items():
        if getattr(args, key) is None:
            value = project.get(key, default)
            if key == "target_metric" and getattr(args, "continue_from", None):
                # None is an explicit inherited condition, too.
                value = parent["contract"]["target_metric"]
            if parent and key in inherited:
                value = parent[inherited[key]]
            setattr(args, key, value)
    for key in (
        "title",
        "objective",
        "oracle_cmd",
        "generator",
        "verifier",
        "base_branch",
    ):
        value = getattr(args, key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("missing or invalid --" + key.replace("_", "-"))
    if args.verifier_review not in ("off", "milestone", "always"):
        raise ValueError("invalid verifier_review")
    if any(
        not isinstance(getattr(args, k), list)
        or not all(isinstance(v, str) and v.strip() for v in getattr(args, k))
        for k in ("protected_path", "write_scope")
    ):
        raise ValueError("protected_path and write_scope must be arrays of paths")
    if any(
        type(v) not in (float, int) or not math.isfinite(v) or v <= 0
        for v in (args.total_budget_usd, args.daily_budget_usd)
    ):
        raise ValueError("positive finite budget caps required")
    if any(
        type(v) is not int or v < 1 for v in (args.max_rounds, args.max_no_progress)
    ):
        raise ValueError("positive round limits required")
    if args.holdout_dir:
        args.holdout_dir = str((root / args.holdout_dir).resolve())
    return router.load_goal_profiles(root)


def binding(profile):
    """Public, non-credential fields, plus a hash covering all launch options."""
    return {
        "name": profile.name,
        "identity": router.canonical_profile_identity(profile),
        "fingerprint": router.profile_fingerprint(profile),
        "reservation_usd": router.estimate_max_reservation_usd(profile),
        "input_usd_per_1m": profile.input_usd_per_1m,
        "cached_input_usd_per_1m": profile.cached_input_usd_per_1m,
        "output_usd_per_1m": profile.output_usd_per_1m,
        "hard_budget": router.profile_allowed_for_budget_policy(profile, "hard"),
    }


def routing(generator, verifier, planner, review, budget_policy, profiles):
    gen, ver = router.assert_cross_vendor(generator, verifier, profiles)
    if not router.profile_allowed_for_budget_policy(gen, budget_policy):
        raise ValueError(
            f"{gen.name} cannot enforce {budget_policy} limits. "
            "Use a compatible worker or explicitly authorize --budget-policy soft"
        )
    if review != "off" and not router.supports_tool_free(ver):
        raise ValueError(
            f"verifier profile {ver.name!r} cannot run tool-free evidence review"
        )
    selected = {"worker": (gen, "handoff" if gen.adapter == "handoff" else "worker")}
    if review != "off":
        selected["reviewer"] = (ver, "reviewer")
    if planner:
        selected["planner"] = (router.resolve_profile(planner, profiles), "planner")
    readiness = {}
    for name, (profile, role) in selected.items():
        issue = router.profile_issue(profile, role)
        if issue:
            raise ValueError(f"{name}: {issue}")
        readiness[name] = router.check_profile_readiness(
            profile, role=role, budget_policy=budget_policy
        )
    return {key: binding(p) for key, (p, _) in selected.items()}, readiness


def set_worker(store, *, goal_id, revision, generator, preview, expect_digest):
    """Preflight outside the write lock. Compare revision, reservations and attempts in the same transaction."""
    goal = store.get_goal(goal_id)
    if goal["revision"] != revision:
        raise ConflictError("stale worker change revision")
    profiles = router.load_goal_profiles(goal["repo_root"])
    roles, readiness = routing(
        generator,
        goal["verifier_profile"],
        goal["planner_profile"],
        goal["verifier_review_mode"],
        goal["budget_policy"],
        profiles,
    )
    worker = roles["worker"]
    if readiness["worker"]["adapter"] == "handoff" and not goal["contract"]:
        raise ValueError("ZCode requires an OpenSpec goal")
    before = ((goal.get("contract") or {}).get("policy", {}).get("roles") or {}).get(
        "worker", {}
    )
    if before.get("fingerprint") != goal["profile_hash"]:
        before = next(
            (
                e["payload"]["after"]
                for e in store.list_events(goal_id, limit=-1)
                if e["kind"] == "goal.worker_changed"
            ),
            {},
        )
    change = {
        "goal_id": goal_id,
        "revision": revision,
        "budget_policy": goal["budget_policy"],
        "before": {
            **before,
            "name": goal["generator_profile"],
            "fingerprint": goal["profile_hash"],
        },
        "after": worker,
        "roles": roles,
    }
    token = contracts.digest(change)
    if preview:
        return {"preview": change, "digest": token, "readiness": readiness}
    if token != expect_digest:
        raise ConflictError("confirm the latest --preview using --expect-digest")
    for role, status in readiness.items():
        if not status["ready"]:
            raise ConflictError(f"{role}: {status['detail']}")
    with store._tx() as conn:
        current = conn.execute(
            "SELECT * FROM goals WHERE goal_id=?", (goal_id,)
        ).fetchone()
        if (
            not current
            or current["revision"] != revision
            or current["phase"] not in ("paused", "active")
        ):
            raise ConflictError("goal closed, blocked or revision changed")
        if current["wait_kind"] or store._pending_approval(conn, goal_id):
            raise ConflictError("goal has pending authorization or budget wait")
        if conn.execute(
            """SELECT 1 FROM attempts WHERE goal_id=? AND
                 (status IN ('reserved','running','committed','verifying') OR promote_old_sha IS NOT NULL)""",
            (goal_id,),
        ).fetchone() or store._has_open_auxiliary_reservation_in_conn(conn, goal_id):
            raise ConflictError("worker has pending work or unsettled charges")
        snap = store._budget_snapshot_in_conn(conn, goal_id)
        if (
            snap.total_reserved_usd > 0
            or worker["reservation_usd"] > snap.dispatchable_usd
        ):
            raise ConflictError("budget does not cover replacement worker")
        conn.execute(
            """UPDATE goals SET generator_profile=?, profile_hash=?, revision=revision+1,
                     updated_at=? WHERE goal_id=?""",
            (worker["name"], worker["fingerprint"], time.time(), goal_id),
        )
        store._append_event(conn, goal_id, "goal.worker_changed", change)
    return {"goal": store.get_goal(goal_id)}


def continuation_request(args) -> str:
    """Pin explicit options so retries work even after the checkout has changed."""
    fields = (
        "change",
        "continue_from",
        "title",
        "objective",
        "oracle_cmd",
        "base_branch",
        "protected_path",
        "write_scope",
        "metric_direction",
        "target_metric",
        "total_budget_usd",
        "daily_budget_usd",
        "max_no_progress",
        "max_rounds",
        "generator",
        "verifier",
        "planner",
        "holdout_dir",
        "verifier_review",
        "budget_policy",
    )
    return contracts.digest({field: getattr(args, field) for field in fields})


def require_replacement_consent(args, contract: dict) -> None:
    if (
        contract.get("series", {}).get("requires_acceptance")
        and not args.accept_replacements
    ):
        raise ConflictError(
            "review the changed obligations and confirm with --accept-replacements"
        )


def confirmed_continuation(store, root, args, request):
    """Do not depend on today's files or today's parent phase for a replay."""
    from .store import request_goal_id

    if args.preview:
        return None
    try:
        goal = store.get_goal(request_goal_id(root, args.request_id))
    except NotFoundError:
        return None
    frozen = goal["contract"] or {}
    contracts.validate_contract(frozen)
    if (
        goal["repo_root"] != str(root)
        or not frozen.get("series")
        or frozen["contract_digest"] != args.expect_digest
        or frozen["policy"].get("continuation_request") != request
    ):
        raise ConflictError("request id reused with different authorization")
    require_replacement_consent(args, frozen)
    return goal


def inherit_continuation(root, args, parent):
    if parent["repo_root"] != str(root):
        raise ConflictError("continuation requires the same repository")
    frozen = parent["contract"]
    contracts.validate_contract(frozen)
    # Pin before loading per-change defaults or running the describe command.
    pinned = {
        "base_branch": parent["working_sha"],
        "protected_path": frozen["protected_paths"],
        "oracle_cmd": frozen["oracle_cmd"],
        "metric_direction": frozen["metric_direction"],
        "target_metric": frozen["target_metric"],
        "verifier_review": frozen["verifier_review_mode"],
        "holdout_dir": parent["holdout_dir"] or "",
        "total_budget_usd": parent["total_budget_usd"],
        "daily_budget_usd": parent["daily_budget_usd"],
        "budget_policy": parent["budget_policy"],
    }
    if args.holdout_dir:
        args.holdout_dir = str((root / args.holdout_dir).resolve())
    for key, value in pinned.items():
        supplied = getattr(args, key)
        if supplied is not None and supplied != value:
            raise ConflictError(f"continuation cannot change --{key.replace('_', '-')}")
        setattr(args, key, value)
    for key in ("title", "objective"):
        if getattr(args, key) is None:
            setattr(args, key, parent[key])
    if args.write_scope is None:
        args.write_scope = frozen["write_scopes"]
    args.parent_goal = args.continue_from
