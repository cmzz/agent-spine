"""CLI access to a project's private skill register and independent trials."""

import json
import sys
from pathlib import Path
from .. import _io
from . import learning, remember, router, learn_queue


def register(sub):
    group = sub.add_parser("learn", help="项目私有经验与独立效果对照")
    group.add_argument("--db")
    actions = group.add_subparsers(required=True, dest="learn_cmd")
    for action in (
        "legacy",
        "enable",
        "status",
        "drain",
        "history",
        "show",
        "compose",
        "trial",
        "enroll",
        "plan",
        "work",
        "stop",
        "reconcile",
    ):
        p = actions.add_parser(action)
        p.add_argument("--repo", default=".")
        if action == "legacy":
            p.add_argument("--result", required=True, type=Path)
        if action == "enable":
            p.add_argument("--profile", required=True)
            p.add_argument("--role", choices=("worker", "planner"), default="worker")
            p.add_argument("--total", type=float, default=0)
            p.add_argument("--daily", type=float)
            p.add_argument("--per-skill", type=float)
        if action == "compose":
            source = p.add_mutually_exclusive_group()
            source.add_argument("--recovery-stdin", action="store_true",
                                help="Read one private request/effect acknowledgment ledger from stdin")
            source.add_argument("--facts", help="JSON object of aggregate integer observations")
            p.add_argument("--expect-digest")
        if action in ("show", "compose", "trial", "stop"):
            p.add_argument("--candidate", required=action != "stop")
        if action == "plan":
            p.add_argument("--goal-id", required=True)
            p.add_argument("--profile", required=True)
        if action == "work":
            p.add_argument("--watch", action="store_true")
        if action == "enroll":
            p.add_argument("--method", choices=sorted(learning._METHODS), required=True)
            p.add_argument(
                "--action",
                choices=sorted(learning._MOVES),
                action="append",
                required=True,
            )
        if action in ("trial", "enroll"):
            p.add_argument("--suite", required=True, type=Path)
            p.add_argument("--expect-digest")
        if action == "reconcile":
            p.add_argument("--digest", required=True)
            p.add_argument("--actual", type=float, required=True)
        p.set_defaults(handler=cmd, _cmd_path=f"learn {action}")


def _run(args):
    from .cli_v3 import _resolve_repo_root, _store_from_args

    if args.learn_cmd == "legacy":
        # The legacy reader must not even create the new database.
        doc = json.loads(args.result.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            raise ValueError("invalid_legacy_result")
        return {"summary": remember.legacy_summary(doc)}
    repo = str(_resolve_repo_root(args.repo))
    if not Path(repo).is_dir():
        raise ValueError("learning_project_missing")
    store = _store_from_args(args)
    op = args.learn_cmd
    if op == "enable":
        profile = router.resolve_profile(args.profile, router.load_goal_profiles(repo))
        return learning.configure(
            store,
            repo,
            profile=profile,
            role=args.role,
            total=args.total,
            daily=args.daily,
            per_skill=args.per_skill,
        )
    if op == "compose":
        from .evolution import compose

        facts = None
        payload = args.facts
        if args.recovery_stdin:
            if not args.expect_digest or sys.stdin.isatty():
                raise ValueError("pinned_recovery_pipe_required")
            payload = sys.stdin.read(4097)
        if payload is not None:
            if len(payload) > 4096:
                raise ValueError("invalid_observations")

            def unique(pairs):
                if len(dict(pairs)) != len(pairs):
                    raise ValueError("invalid_observations")
                return dict(pairs)

            try:
                facts = json.loads(payload, object_pairs_hook=unique)
            except (ValueError, RecursionError):
                raise ValueError("invalid_observations") from None
            if type(facts) is not dict:
                raise ValueError("invalid_observations")
        if args.recovery_stdin:
            return compose(store, repo, args.candidate, recovery=facts, expect_digest=args.expect_digest)
        return compose(store, repo, args.candidate, facts=facts, expect_digest=args.expect_digest)
    if op == "show":
        return learning.describe(store, repo, args.candidate)
    if op == "history":
        return {"history": learning.history(store, repo)}
    if op == "drain":
        return learning.drain(store, repo)
    if op == "enroll":
        return learn_queue.enroll(
            store, repo, args.method, args.action, args.suite, args.expect_digest
        )
    if op == "plan":
        profile = router.resolve_profile(args.profile, router.load_goal_profiles(repo))
        return learning.initial_plan(store, repo, args.goal_id, profile)
    if op == "work":
        return learn_queue.run(store, repo, args.watch)
    if op == "trial":
        return learning.trial(
            store, repo, args.candidate, args.suite, args.expect_digest
        )
    if op == "stop":
        learning.stop(store, repo, args.candidate)
    if op == "reconcile":
        return learning.reconcile(store, repo, args.digest, args.actual)
    return learning.status(store, repo)


def cmd(args):
    try:
        result = _run(args)
    except Exception as exc:
        reason = str(exc)
        if (
            not isinstance(exc, ValueError)
            or not reason.isidentifier()
            or len(reason) > 80
        ):
            reason = type(exc).__name__
        _io.emit_error("learning_unavailable", reason, exit_code=1)
        return
    _io.emit({"ok": True, **result})
