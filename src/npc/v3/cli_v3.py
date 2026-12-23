"""CLI subcommands for Spine persistent goals (wired into ``npc.cli``)."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from npc import __version__
from .. import _io
from . import challenge, contracts, external, host
from . import daemon as _daemon
from . import digest as _digest
from . import oracle as _oracle
from . import registry as _registry
from . import router as _router
from .store import ConflictError, NotFoundError, SpineStore, default_db_path


def _resolve_repo_root(explicit_repo: str | None = None) -> Path:
    base = Path(explicit_repo).resolve() if explicit_repo else Path.cwd().resolve()
    proc = subprocess.run(
        ["git", "-C", str(base), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip()).resolve()
    return base


def _resolve_db_path(args: argparse.Namespace, repo_root: Path | None = None) -> Path:
    db = getattr(args, "db", None) or os.environ.get("SPINE_DB_PATH")
    if db:
        return Path(db)
    root = repo_root if repo_root is not None else _resolve_repo_root(getattr(args, "repo", None))
    return default_db_path(root)


def _store_from_args(args: argparse.Namespace) -> SpineStore:
    path = _resolve_db_path(args)
    if hasattr(args, "caller"):
        return host.HostStore(path, args.caller, approval_id=getattr(args, "approval_id", None),
                              revision=getattr(args, "revision", None))
    return SpineStore(path)


def _registry_from_args(args: argparse.Namespace) -> _registry.ToolRegistry:
    root = getattr(args, "registry_dir", None)
    return _registry.ToolRegistry(
        Path(root) if root else _registry.default_registry_dir()
    )


def register_v3_parsers(sub: argparse._SubParsersAction) -> None:
    """Attach Spine command groups to the root ``npc`` parser."""

    from . import collaboration, learn_cli
    collaboration.register(sub)
    learn_cli.register(sub)

    # ===== goal =====
    p_goal = sub.add_parser("goal", help="持久目标与跨变更接续")
    p_goal.add_argument("--db", default=None, help="覆盖 SQLite 数据库路径")
    sub_goal = p_goal.add_subparsers(dest="goal_cmd", required=True)

    p_gc = sub_goal.add_parser("create", help="创建新的持久目标")
    p_gc.add_argument("--repo", default=".")
    p_gc.add_argument("--change", help="绑定单一 OpenSpec change ID")
    p_gc.add_argument("--request-id", help="同一创建请求在跨宿主重试时复用")
    parent = p_gc.add_mutually_exclusive_group()
    parent.add_argument("--parent-goal", help="关联一个独立目标，不继承交付与账本")
    parent.add_argument("--continue-from", help="从已验或暂停的版本接续，保留承诺、基线和累计费用")
    p_gc.add_argument("--accept-replacements", action="store_true", help="显式确认预览中被替换或退出的承诺")
    confirm = p_gc.add_mutually_exclusive_group()
    confirm.add_argument("--preview", action="store_true")
    confirm.add_argument("--expect-digest")
    p_gc.add_argument("--title")
    p_gc.add_argument("--objective")
    p_gc.add_argument("--verifier-cmd", "--oracle-cmd", dest="oracle_cmd", help="独立验收命令")
    p_gc.add_argument("--base-branch")
    p_gc.add_argument("--protected-path", action="append")
    p_gc.add_argument("--write-scope", action="append")
    p_gc.add_argument("--metric-direction", choices=["higher", "lower"])
    p_gc.add_argument("--target-metric", type=float)
    p_gc.add_argument("--total-budget-usd", type=float)
    p_gc.add_argument("--daily-budget-usd", type=float)
    p_gc.add_argument("--max-no-progress", type=int)
    p_gc.add_argument("--max-rounds", type=int)
    p_gc.add_argument("--generator", "--worker", dest="generator")
    p_gc.add_argument("--verifier")
    p_gc.add_argument("--planner")
    p_gc.add_argument("--holdout-dir", help="独立验收目录，须在仓库之外")
    p_gc.add_argument("--verifier-review", choices=["off", "milestone", "always"])
    p_gc.add_argument("--budget-policy", choices=["hard", "soft"],
                      help="hard 强制本次上限，soft 允许事后按真实费用结算")
    p_gc.set_defaults(handler=cmd_goal_create, _cmd_path="goal create")

    p_gl = sub_goal.add_parser("list", help="列出持久目标")
    p_gl.add_argument("--phase", default=None)
    p_gl.set_defaults(handler=cmd_goal_list, _cmd_path="goal list")

    p_gs = sub_goal.add_parser("show", help="查看目标详情与预算快照")
    p_gs.add_argument("--goal-id", required=True)
    p_gs.set_defaults(handler=cmd_goal_show, _cmd_path="goal show")

    p_series = sub_goal.add_parser("series", help="查看跨变更版本、验收证据与影响预测的漏判")
    p_series.add_argument("--goal-id", required=True, help="任一版本的目标 ID")
    p_series.set_defaults(handler=cmd_goal_series, _cmd_path="goal series")

    p_ch = sub_goal.add_parser("challenge", help="用外置用例对照指定版本的原交付和后继提交，保留原签收")
    p_ch.add_argument("--goal-id", required=True, help="要复查的已验收版本")
    p_ch.add_argument("--candidate", required=True, help="后继提交或 Git 引用")
    p_ch.add_argument("--suite", required=True, help="仓库外的可信复测目录，含 judge.py 与 openspec/")
    p_ch.add_argument("--change", required=True, help="独立用例的 OpenSpec 变更名")
    p_ch.add_argument("--include-path", action="append", default=[], help="仅本次复测包含的额外差异文件，可重复")
    p_ch.add_argument("--repeat", type=int, default=1, metavar="N", help="两侧各复测 1 至 5 轮，默认 1 轮")
    confirm = p_ch.add_mutually_exclusive_group(required=True)
    confirm.add_argument("--preview", action="store_true", help="核对输入，不执行用例")
    confirm.add_argument("--expect-digest", help="确认输入摘要并运行外置用例")
    p_ch.set_defaults(handler=cmd_goal_challenge, _cmd_path="goal challenge")

    p_gt = sub_goal.add_parser("add-task", help="向目标就绪队列追加任务")
    p_gt.add_argument("--goal-id", required=True)
    p_gt.add_argument("--subject", required=True)
    p_gt.add_argument("--description", required=True)
    p_gt.add_argument("--kind", default="code")
    p_gt.add_argument("--depends-on", action="append", default=[])
    p_gt.add_argument("--priority", type=int, default=100)
    p_gt.add_argument("--task-key")
    p_gt.add_argument("--scenario", action="append")
    p_gt.add_argument("--optional", action="store_true")
    p_gt.add_argument("--write-scope", action="append")
    p_gt.set_defaults(handler=cmd_goal_add_task, _cmd_path="goal add-task")

    p_start = sub_goal.add_parser("start", help="原子确认完整初始计划")
    p_start.add_argument("--goal-id", required=True)
    p_start.add_argument("--plan-digest", required=True)
    p_start.add_argument("--start-key", required=True)
    p_start.add_argument("--adopted-offer", default=None, help="显式确认采纳的初始规划建议 offer_id（或 none）")
    p_start.set_defaults(handler=cmd_goal_start, _cmd_path="goal start")

    p_worker = sub_goal.add_parser("set-worker", help="检查点预览并确认更换执行端")
    p_worker.add_argument("--goal-id", required=True)
    p_worker.add_argument("--revision", type=int, required=True)
    p_worker.add_argument("--generator", "--worker", dest="generator", required=True)
    auth = p_worker.add_mutually_exclusive_group(required=True)
    auth.add_argument("--preview", action="store_true")
    auth.add_argument("--expect-digest")
    p_worker.set_defaults(handler=cmd_goal_set_worker, _cmd_path="goal set-worker")

    p_gp = sub_goal.add_parser("pause", help="暂停目标")
    p_gp.add_argument("--goal-id", required=True)
    p_gp.add_argument("--reason", default="manual_pause")
    p_gp.set_defaults(handler=cmd_goal_pause, _cmd_path="goal pause")

    p_gr = sub_goal.add_parser("resume", help="恢复目标")
    p_gr.add_argument("--goal-id", required=True)
    p_gr.add_argument("--add-rounds", type=int, default=0, help="恢复时追加最大轮次")
    p_gr.add_argument("--add-budget-usd", type=float, default=0.0, help="恢复时追加总预算上限")
    p_gr.add_argument("--add-daily-budget-usd", type=float, default=0.0, help="恢复时追加单日预算上限")
    p_gr.add_argument("--retry-failed", action="store_true", help="恢复时重置失败任务为 pending")
    p_gr.set_defaults(handler=cmd_goal_resume, _cmd_path="goal resume")

    p_ga = sub_goal.add_parser("approve", help="审批挂起的人类决策项")
    p_ga.add_argument("--approval-id", required=True)
    p_ga.add_argument("--decision", choices=["approved", "rejected"], default="approved")
    p_ga.add_argument("--note", default="")
    p_ga.add_argument("--resume-goal", action="store_true")
    p_ga.add_argument("--add-budget-usd", type=float, default=0.0)
    p_ga.add_argument("--add-daily-budget-usd", type=float, default=0.0)
    p_ga.add_argument("--add-rounds", type=int, default=0, help="审批通过时追加最大轮次")
    p_ga.add_argument("--retry-failed", action="store_true", help="恢复目标时重置失败任务为 pending")
    p_ga.set_defaults(handler=cmd_goal_approve, _cmd_path="goal approve")

    p_gd = sub_goal.add_parser("digest", help="输出 Executive Digest 简报")
    p_gd.add_argument("--goal-id", required=True)
    p_gd.add_argument("--format", choices=["json", "markdown"], default="json")
    p_gd.set_defaults(handler=cmd_goal_digest, _cmd_path="goal digest")

    p_gweb = sub_goal.add_parser("dashboard", help="启动本地 Mission Control 作战台")
    p_gweb.add_argument("--host", default="127.0.0.1")
    p_gweb.add_argument("--port", type=int, default=8765)
    p_gweb.set_defaults(handler=cmd_goal_dashboard, _cmd_path="goal dashboard")

    for cmd in (p_gc, p_gl, p_gs, p_gt, p_start, p_worker, p_gp, p_gr, p_ga, p_gd, p_series, p_ch):
        cmd.add_argument("--host", dest="caller", choices=host.HOSTS, default="cli")
    for cmd in (p_gp, p_gr, p_ga):
        cmd.add_argument("--revision", type=int, help="当前 goal show 的版本")
    external.register(sub_goal)
    sub_goal.choices["handoff"].add_argument("--host", dest="caller", choices=host.HOSTS, default="cli")

    # ===== daemon =====
    p_daemon = sub.add_parser("daemon", help="跨重启自主守护调度器")
    p_daemon.add_argument("--db", default=None)
    sub_daemon = p_daemon.add_subparsers(dest="daemon_cmd", required=True)

    p_dr = sub_daemon.add_parser("run", help="运行守护循环（支持 --once / --max-ticks）")
    p_dr.add_argument("--goal-id", default=None)
    p_dr.add_argument("--once", action="store_true")
    p_dr.add_argument("--max-ticks", type=int, default=None)
    p_dr.add_argument("--poll-sec", type=float, default=5.0)
    p_dr.set_defaults(handler=cmd_daemon_run, _cmd_path="daemon run")

    p_drec = sub_daemon.add_parser("reconcile", help="手动触发 3 点崩溃恢复对账")
    p_drec.add_argument("--goal-id", required=True)
    p_drec.set_defaults(handler=cmd_daemon_reconcile, _cmd_path="daemon reconcile")

    # ===== oracle / verifier =====
    p_oracle = sub.add_parser(
        "oracle",
        aliases=["verifier"],
        help="独立防作弊验收裁判（别名 verifier）",
    )
    sub_oracle = p_oracle.add_subparsers(dest="oracle_cmd", required=True)
    p_ov = sub_oracle.add_parser("verify", help="对工作区执行独立 Verifier/Oracle 验收")
    p_ov.add_argument("--worktree", default=".")
    p_ov.add_argument(
        "--verifier-cmd",
        "--oracle-cmd",
        dest="oracle_cmd",
        required=True,
        help="独立验收命令（兼容别名 --oracle-cmd）",
    )
    p_ov.add_argument("--base-commit", default=None)
    p_ov.add_argument("--holdout-dir", default=None)
    p_ov.add_argument("--timeout-sec", type=int, default=300)
    p_ov.set_defaults(handler=cmd_oracle_verify, _cmd_path="oracle verify")

    # ===== ledger =====
    p_ledger = sub.add_parser("ledger", help="美元硬预算账本")
    p_ledger.add_argument("--db", default=None)
    sub_ledger = p_ledger.add_subparsers(dest="ledger_cmd", required=True)
    p_ls = sub_ledger.add_parser("show", help="查看目标预算快照与明细")
    p_ls.add_argument("--goal-id", required=True)
    p_ls.set_defaults(handler=cmd_ledger_show, _cmd_path="ledger show")

    # ===== registry =====
    p_reg = sub.add_parser("registry", help="跨 run 验收工具库（HarnessGym）")
    p_reg.add_argument("--registry-dir", default=None)
    sub_reg = p_reg.add_subparsers(dest="registry_cmd", required=True)

    p_rl = sub_reg.add_parser("list", help="列出已验收合格的工具")
    p_rl.add_argument("--all", action="store_true")
    p_rl.set_defaults(handler=cmd_registry_list, _cmd_path="registry list")

    p_rr = sub_reg.add_parser("register", help="注册候选工具")
    p_rr.add_argument("--name", required=True)
    p_rr.add_argument("--script", required=True)
    p_rr.add_argument("--test-cmd", required=True)
    p_rr.add_argument("--description", required=True)
    p_rr.set_defaults(handler=cmd_registry_register, _cmd_path="registry register")

    p_rq = sub_reg.add_parser("qualify", help="在干净隔离沙箱中验收候选工具")
    p_rq.add_argument("--name", required=True)
    p_rq.add_argument("--test-cmd", default=None, help="可信验收方覆盖测试命令")
    p_rq.set_defaults(handler=cmd_registry_qualify, _cmd_path="registry qualify")

    # ===== router =====
    p_rtr = sub.add_parser("router", help="跨厂商/国产/开源模型路由器")
    sub_rtr = p_rtr.add_subparsers(dest="router_cmd", required=True)
    p_rtrl = sub_rtr.add_parser("list", help="列出内置与自定义模型/CLI 配置及就绪状态")
    p_rtrl.set_defaults(handler=cmd_router_list, _cmd_path="router list")


# ============================================================
# Handlers
# ============================================================


def cmd_goal_create(args: argparse.Namespace) -> None:
    try:
        root = _resolve_repo_root(args.repo)
        if args.change is not None:
            if not args.preview and not (args.expect_digest and (args.request_id or "").strip()):
                raise ValueError("confirm --change using --expect-digest and --request-id")
        elif any((args.preview, args.expect_digest, args.request_id, args.write_scope, args.parent_goal)):
            raise ValueError("OpenSpec options require --change")
        if args.accept_replacements and (args.preview or not args.continue_from):
            raise ValueError("--accept-replacements is only for confirming a continuation")
        store = parent = None
        extra = {}
        if args.continue_from is not None:
            if not args.change or not args.continue_from.strip():
                raise ValueError("--continue-from requires a parent ID and --change")
            db = _resolve_db_path(args, root)
            if not db.is_file():
                raise NotFoundError("no existing goal database for continuation")
            store = _store_from_args(args)
            request = host.continuation_request(args)
            try:
                parent = store.series_parent(args.continue_from)
            except ConflictError:
                replay = host.confirmed_continuation(store, root, args, request)
                if not replay:
                    raise
                _io.emit({"ok": True, "goal": replay, "replayed": True})
                return
            host.inherit_continuation(root, args, parent)
            extra = {"continuation_request": request}
        elif args.parent_goal:
            store = _store_from_args(args)
            parent = store.get_goal(args.parent_goal)
        args.budget_policy = args.budget_policy or "hard"
        profiles = host.resolve_defaults(args, root, parent)
        if not args.change and args.write_scope:
            raise ValueError("--write-scope requires --change")
        roles, readiness = host.routing(args.generator, args.verifier, args.planner, args.verifier_review,
                                       args.budget_policy, profiles)
        if not args.change and readiness["worker"]["adapter"] == "handoff":
            raise ValueError("ZCode requires an OpenSpec goal")
        policy = dict(title=args.title, objective=args.objective, base_branch=args.base_branch,
                      total_budget_usd=args.total_budget_usd, daily_budget_usd=args.daily_budget_usd,
                      max_no_progress_rounds=args.max_no_progress, max_rounds=args.max_rounds,
                      generator_profile=roles["worker"]["name"],
                      verifier_profile=_router.resolve_profile(args.verifier, profiles).name,
                      planner_profile=roles.get("planner", {}).get("name"),
                      budget_policy=args.budget_policy, parent_goal=args.parent_goal)
        common = dict(oracle_cmd=args.oracle_cmd, protected_paths=args.protected_path,
                      metric_direction=args.metric_direction, target_metric=args.target_metric,
                      verifier_review_mode=args.verifier_review, holdout_dir=args.holdout_dir)
        contract = None
        hashes = {}
        if args.change is not None:
            contract = contracts.compile_contract(
                root, args.change, base_branch=args.base_branch, **common, write_scopes=args.write_scope,
                expect_digest=args.expect_digest, predecessor=parent if args.continue_from else None,
                policy={**policy, **extra, "roles": roles, "repo_root": str(root),
                    "holdout_reference": contracts.digest(args.holdout_dir) if args.holdout_dir else None},
            )
            if args.preview:
                preview = {k: v for k, v in contract.items() if k != "sources"}
                if args.continue_from:
                    preview["series_budget"] = store.get_budget_snapshot(args.continue_from).to_dict()
                _io.emit({"ok": True, "preview": preview, "digest": contract["contract_digest"],
                          "request_id": args.request_id, "readiness": readiness, "host": args.caller})
                return
            host.require_replacement_consent(args, contract)
            common["protected_paths"] = contract["protected_paths"]
        elif args.protected_path:
            hashes = _oracle.snapshot_protected_hashes(root, args.protected_path)
        store = store or _store_from_args(args)
        if parent and not args.continue_from:
            store.parent_revision = (parent["goal_id"], parent["revision"])
        goal = store.create_goal(
            repo_root=root, **common, **policy, protected_hashes=hashes, contract=contract,
            request_id=args.request_id, profile_hash=roles["worker"]["fingerprint"], host=args.caller,
            accept_replacements=args.accept_replacements,
        )
        _io.emit({"ok": True, "goal": goal, "readiness": readiness})
    except Exception as exc:
        _io.emit_error("goal_create_failed", str(exc), exit_code=1)


def cmd_goal_set_worker(args):
    try:
        result = host.set_worker(_store_from_args(args), goal_id=args.goal_id, revision=args.revision,
                                 generator=args.generator, preview=args.preview, expect_digest=args.expect_digest)
        _io.emit({"ok": True, **result})
    except Exception as exc:
        _io.emit_error("set_worker_failed", str(exc), exit_code=1)


def cmd_goal_start(args):
    try:
        if not args.start_key.strip():
            raise ValueError("nonempty --start-key required")
        goal = _store_from_args(args).start(
            args.goal_id,
            args.plan_digest,
            args.start_key,
            args.caller,
            adopted_offer=getattr(args, "adopted_offer", None),
        )
        _io.emit({"ok": True, "goal": goal})
    except Exception as exc:
        _io.emit_error("goal_start_failed", str(exc), exit_code=1)


def cmd_goal_list(args: argparse.Namespace) -> None:
    store = _store_from_args(args)
    _io.emit({"ok": True, "goals": store.list_goals(phase=args.phase)})


def cmd_goal_show(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        data = _digest.build_digest_data(store, args.goal_id)
        store.viewed(args.goal_id, "show")
        _io.emit({"ok": True, **data})
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)


def cmd_goal_series(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        report = _digest.series_report(store, args.goal_id)
        store.viewed(args.goal_id, "series")
        _io.emit({"ok": True, **report})
    except Exception as exc:
        _io.emit_error("series_failed", str(exc), exit_code=1)


def cmd_goal_challenge(args: argparse.Namespace) -> None:
    try:
        path = _resolve_db_path(args)
        if not path.is_file():
            raise ValueError("challenge_missing_goal_db")
        result = challenge.compare(
            _store_from_args(args), goal_id=args.goal_id, candidate=args.candidate,
            suite=args.suite, change=args.change, expect_digest=args.expect_digest,
            include_paths=args.include_path, repeat=args.repeat,
        )
    except Exception as exc:
        result = {"ok": False, "comparable": False, "error": "challenge_failed", "message": str(exc)}
    _io.emit(result)
    if not result["ok"]:
        sys.exit(1)


def cmd_goal_add_task(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        task = store.add_task(
            args.goal_id,
            subject=args.subject,
            description=args.description,
            kind=args.kind,
            depends_on=args.depends_on,
            priority=args.priority,
            task_key=args.task_key, optional=args.optional, scenario_ids=args.scenario,
            write_scopes=args.write_scope,
        )
        _io.emit({"ok": True, "task": task})
    except Exception as exc:
        _io.emit_error("add_task_failed", str(exc), exit_code=1)


def cmd_goal_pause(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        g = store.get_goal(args.goal_id)
        if args.caller != "cli" and args.revision is None:
            raise ConflictError("host changes require --revision from goal show")
        updated = store.update_goal_phase(
            args.goal_id,
            expected_revision=args.revision if args.revision is not None else g["revision"],
            phase="paused",
            blocked_code="manual_pause",
            blocked_message=args.reason,
        )
        _io.emit({"ok": True, "goal": updated})
    except (NotFoundError, ConflictError) as exc:
        _io.emit_error("goal_pause_failed", str(exc), exit_code=1)


def cmd_goal_resume(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        g = store.get_goal(args.goal_id)
        if args.caller != "cli" and args.revision is None:
            raise ConflictError("host changes require --revision from goal show")
        updated = store.update_goal_phase(
            args.goal_id,
            expected_revision=args.revision if args.revision is not None else g["revision"],
            phase="active",
            add_max_rounds=args.add_rounds,
            retry_failed_tasks=args.retry_failed,
            add_total_budget_usd=args.add_budget_usd,
            add_daily_budget_usd=args.add_daily_budget_usd,
        )
        _io.emit({"ok": True, "goal": updated})
    except (NotFoundError, ConflictError, ValueError) as exc:
        _io.emit_error("goal_resume_failed", str(exc), exit_code=1)


def cmd_goal_approve(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        res = store.decide_approval(
            args.approval_id,
            decision=args.decision,
            note=args.note,
            resume_goal=args.resume_goal,
            add_total_budget_usd=args.add_budget_usd,
            add_daily_budget_usd=args.add_daily_budget_usd,
            add_max_rounds=args.add_rounds,
            retry_failed_tasks=args.retry_failed,
        )
        _io.emit({"ok": True, "approval": res})
    except Exception as exc:
        _io.emit_error("approval_failed", str(exc), exit_code=1)


def cmd_goal_digest(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        store.get_goal(args.goal_id)
        store.viewed(args.goal_id, "digest")
        if args.format == "markdown":
            print(_digest.render_digest_markdown(store, args.goal_id))
        else:
            _io.emit({"ok": True, **_digest.build_digest_data(store, args.goal_id)})
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)


def cmd_goal_dashboard(args: argparse.Namespace) -> None:
    store = _store_from_args(args)
    server = _digest.make_dashboard_server(store, host=args.host, port=args.port)
    _io.warn(f"Spine {__version__} Mission Control listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def cmd_daemon_run(args: argparse.Namespace) -> None:
    # A service may run forever. Send a safe signal immediately and keep
    # the count independent of the scheduler's bounded recent-results list.
    failures = 0

    def on_failure(result: dict) -> None:
        nonlocal failures
        failures += 1
        _io.warn(f"daemon {result['action']} goal={result['goal_id']!r}")

    try:
        results = _daemon.run_daemon(
            _store_from_args(args),
            goal_id=args.goal_id,
            max_ticks=1 if args.once else args.max_ticks,
            poll_sec=args.poll_sec,
            use_worktree=True,
            on_failure=on_failure,
        )
    except Exception as exc:
        _io.emit_error("daemon_failed", type(exc).__name__, exit_code=1)
        return
    if failures:
        _io.emit({"ok": False, "failure_count": failures, "ticks": results})
        raise SystemExit(1)
    _io.emit({"ok": True, "ticks": results})


def cmd_daemon_reconcile(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        res = _daemon.reconcile_goal(store, args.goal_id)
        _io.emit({"ok": True, **res})
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)


def cmd_oracle_verify(args: argparse.Namespace) -> None:
    rec = _oracle.run_oracle(
        worktree=Path(args.worktree),
        oracle_cmd=args.oracle_cmd,
        base_commit=args.base_commit,
        holdout_dir=args.holdout_dir,
        timeout_sec=args.timeout_sec,
    )
    _io.emit({"ok": rec.passed, "receipt": rec.to_dict()})
    if not rec.passed:
        sys.exit(1)


def cmd_ledger_show(args: argparse.Namespace) -> None:
    try:
        store = _store_from_args(args)
        _io.emit(
            {
                "ok": True,
                "snapshot": store.get_budget_snapshot(args.goal_id).to_dict(),
                "entries": store.list_ledger(args.goal_id),
            }
        )
    except NotFoundError as exc:
        _io.emit_error("not_found", str(exc), exit_code=1)


def cmd_registry_list(args: argparse.Namespace) -> None:
    reg = _registry_from_args(args)
    tools = reg.list_all() if args.all else reg.list_qualified()
    _io.emit({"ok": True, "tools": tools})


def cmd_registry_register(args: argparse.Namespace) -> None:
    try:
        reg = _registry_from_args(args)
        entry = reg.register_candidate(
            name=args.name,
            script_path=Path(args.script),
            test_cmd=args.test_cmd,
            description=args.description,
        )
        _io.emit({"ok": True, "tool": entry})
    except Exception as exc:
        _io.emit_error("registry_register_failed", str(exc), exit_code=1)


def cmd_registry_qualify(args: argparse.Namespace) -> None:
    try:
        reg = _registry_from_args(args)
        entry = reg.qualify(args.name, test_cmd=args.test_cmd)
        ok = entry["status"] == "qualified"
        _io.emit({"ok": ok, "tool": entry})
        if not ok:
            sys.exit(1)
    except Exception as exc:
        _io.emit_error("registry_qualify_failed", str(exc), exit_code=1)


def cmd_router_list(args: argparse.Namespace) -> None:
    profiles = _router.load_profiles()
    items = []
    for name in sorted(profiles):
        p = profiles[name]
        status = _router.check_profile_readiness(p)
        items.append({**host.binding(p), **status, "vendor": p.vendor, "tier": p.tier, "model": p.model})
    _io.emit({"ok": True, "profiles": items})
