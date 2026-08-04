"""Sub-agent prompt 渲染与 spawn 引导语生成（v1.0.0 起）。

两个 handler：

- ``prompt_render``：把 §A Implementer / §B Fixer 模板渲染到 disk
- ``spawn_prompt``：生成给 Claude ``Agent`` 工具 ``prompt`` 字段的薄引导语

两者均从 STATE_JSON 自包含 resolve seq / base / implement_commit /
categories_seen / blocking_trend，调用方仅需传 ``--phase`` 与 ``--change-id``
（fix 阶段加 ``--round``）。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import _io, paths as _paths, pipeline as _pipeline, telemetry as _telemetry, templates, trend as _trend
from .config import load_config
from .fixer import render_findings
from .review import parse_review
from .state import read_state, update_state


# ============================================================
# Agent 调用 timeout 预算（渐进退避）
# ============================================================

# 默认值参见 skill.md v3 设计文档：base 1800s / mult 1.2 / max 3600s / 最多 5 次 record-timeout
TIMEOUT_BASE_SEC_DEFAULT = 1800
TIMEOUT_MULTIPLIER_DEFAULT = 1.2
TIMEOUT_MAX_SEC_DEFAULT = 3600
TIMEOUT_EXHAUSTED_AT_RETRIES = 5  # retries 达到该值即视为耗尽（含两次撞 3600 上限）


def _compute_budget(retries: int, base: int, mult: float, max_sec: int) -> int:
    raw = base * (mult ** max(0, int(retries)))
    return int(min(raw, max_sec))


def _resolve_implement_lessons_path(p: _paths.Paths) -> str | None:
    """run 级 lessons.md 存在且非空 → 返回绝对路径；否则 None（条件同 coder 侧，design D3）。"""
    lessons_path = p.run_dir / "lessons.md"
    try:
        if lessons_path.is_file() and lessons_path.stat().st_size > 0:
            return str(lessons_path.resolve())
    except OSError:
        return None
    return None


def _exhausted(retries: int) -> bool:
    return retries >= TIMEOUT_EXHAUSTED_AT_RETRIES


# ----------------------------- 内部辅助 -----------------------------


def _resolve_seq(state: dict, change_id: str, explicit_seq: int | None) -> int:
    """按 change_id 在 state.progress 里找 seq；若 explicit_seq 给定则校验一致。"""
    progress = state.get("progress") or []
    matches = [p["seq"] for p in progress if p.get("change_id") == change_id]
    if not matches:
        raise ValueError(
            f"change_id={change_id!r} 不在 STATE_JSON.progress 中；"
            f"请先 `npc state add-change` 或检查 plan_order"
        )
    if len(matches) > 1:
        raise ValueError(f"change_id={change_id!r} 在 progress 中出现多次：seq={matches}")
    found = matches[0]
    if explicit_seq is not None and explicit_seq != found:
        raise ValueError(f"--seq={explicit_seq} 与 state 中 change_id={change_id} 的 seq={found} 不一致")
    return found


def _resolve_progress_entry(state: dict, seq: int) -> dict:
    progress = state.get("progress") or []
    if not (1 <= seq <= len(progress)):
        raise ValueError(f"seq={seq} 越界（total={len(progress)}）")
    return progress[seq - 1]


def _default_prompt_path(base: Path, phase: str, round_n: int | None) -> Path:
    if phase == "implement":
        return base / "implement.prompt.md"
    if phase == "fix":
        if round_n is None:
            raise ValueError("fix 阶段必须传 --round")
        return base / f"round-{round_n}.fix.prompt.md"
    raise ValueError(f"未知 phase：{phase!r}")


def _default_review_path(base: Path, round_n: int) -> Path:
    """fix round N 渲染时默认引用 round-(N-1).review.json 中的 blocking findings。"""
    return base / f"round-{round_n - 1}.review.json"


def _render_eviction_md(ev_data: dict) -> str:
    """将 eviction context dict 渲染为注入 fixer prompt 的 Markdown 段。"""
    reason = ev_data.get("reason", "unknown")
    eviction_count = ev_data.get("eviction_count", 1)
    conflict_files = ev_data.get("conflict_files") or []
    conflict_diff = ev_data.get("conflict_diff") or ""
    test_output = ev_data.get("test_output") or ""
    instructions = ev_data.get("instructions") or ""

    lines = [
        "## Merge Queue Eviction Context",
        "",
        f"**reason**: {reason}  **eviction_count**: {eviction_count}",
        "",
    ]
    if instructions:
        lines += ["**指令**：", "", instructions, ""]
    if conflict_files:
        lines += ["**冲突文件**：", ""]
        for f in conflict_files:
            lines.append(f"- {f}")
        lines.append("")
    if conflict_diff:
        # 截断 diff 至 3000 字符防止 prompt 过大
        diff_text = conflict_diff[:3000]
        lines += ["**冲突 diff（摘要）**：", "", "```diff", diff_text, "```", ""]
    if test_output:
        output_text = test_output[:2000]
        lines += ["**测试输出（摘要）**：", "", "```", output_text, "```", ""]
    return "\n".join(lines)


# ----------------------------- CLI handlers -----------------------------


def prompt_render(args: argparse.Namespace) -> None:
    """``npc agent prompt render --phase {implement|fix} --change-id CID [...]``。

    Implement 路径：
        渲染 §A Implementer 模板到 ``$BASE/implement.prompt.md``。

    Fix 路径：
        - 读 ``--review-json``（默认 ``$BASE/round-{N-1}.review.json``）抽 blocking findings
        - 从 state 取 implement_commit / categories_seen / blocking_trend
        - 渲染 §B Fixer 模板到 ``$BASE/round-N.fix.prompt.md``
    """
    try:
        p = _paths.load_paths(args)
    except _paths.PathsError as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return

    try:
        state = read_state(p.state_json)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        _io.emit_error("env_missing", f"读取 STATE_JSON 失败：{e}", exit_code=3)
        return

    try:
        seq = _resolve_seq(state, args.change_id, args.seq)
        entry = _resolve_progress_entry(state, seq)
    except ValueError as e:
        _io.emit_error("state_inconsistent", str(e), exit_code=1)
        return

    base = Path(entry.get("base") or _paths.base_for(p, seq, args.change_id))
    base.mkdir(parents=True, exist_ok=True)

    phase = args.phase
    round_n = args.round_n

    if phase == "fix" and round_n is None:
        _io.emit_error("missing_round", "fix 阶段必须传 --round", exit_code=2)
        return
    if phase == "implement" and round_n is not None:
        _io.emit_error(
            "round_not_allowed", "implement 阶段不接受 --round（implement 是单次 phase）", exit_code=2
        )
        return

    try:
        output = Path(args.output) if args.output else _default_prompt_path(base, phase, round_n)
    except ValueError as e:
        _io.emit_error("invalid_args", str(e), exit_code=2)
        return
    output.parent.mkdir(parents=True, exist_ok=True)

    if phase == "implement":
        text = templates.render_implementer(
            change_id=args.change_id,
            base=str(base),
            repo_root=str(p.repo_root),
            lessons_path=_resolve_implement_lessons_path(p),
        )
        meta_extra: dict = {}
    else:  # fix
        implement_commit = args.implement_commit or entry.get("implement_commit")
        if not implement_commit:
            _io.emit_error(
                "missing_implement_commit",
                "fix 渲染需要 implement_commit；请先 `npc implement record` 或传 --implement-commit",
                exit_code=2,
            )
            return

        review_path = Path(args.review_json) if args.review_json else _default_review_path(base, round_n)
        if not review_path.exists():
            _io.emit_error(
                "review_not_found",
                f"review.json 不存在：{review_path}（默认取 round-{round_n - 1}.review.json）",
                exit_code=3,
            )
            return
        try:
            review_data = json.loads(review_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            _io.emit_error("invalid_json", f"review.json 解析失败：{e}", exit_code=1)
            return
        try:
            parsed = parse_review(review_data)
        except ValueError as e:
            _io.emit_error("invalid_schema", f"review.json schema 不合法：{e}", exit_code=1)
            return

        findings_md = render_findings(parsed["blocking_findings"])

        # 检测 eviction 文件：<base>/<change_id>.eviction.json 或 run_dir/<change_id>.eviction.json
        eviction_md = ""
        eviction_candidates = [
            base / f"{args.change_id}.eviction.json",
            p.run_dir / f"{args.change_id}.eviction.json",
        ]
        for ev_path in eviction_candidates:
            if ev_path.is_file():
                try:
                    ev_data = json.loads(ev_path.read_text(encoding="utf-8"))
                    eviction_md = _render_eviction_md(ev_data)
                except Exception:
                    pass
                break

        # 连续计数：从 entry["phases"] 现场重算（与 coder._render_prompt_file 共享同一份
        # trend.py 纯函数，design D2），MUST NOT 打开 round-*.review.json。
        phases = entry.get("phases") or {}
        streaks = _trend.category_streaks(phases)
        threshold = load_config(p.repo_root).coder.category_streak_threshold

        text = templates.render_fixer(
            change_id=args.change_id,
            round_n=round_n,
            implement_commit=implement_commit,
            base=str(base),
            repo_root=str(p.repo_root),
            blocking_findings_md=findings_md,
            categories_seen=entry.get("categories_seen") or [],
            blocking_trend=entry.get("blocking_trend") or [],
            eviction_md=eviction_md,
            category_streaks=streaks,
            category_streak_threshold=threshold,
        )
        meta_extra = {
            "round": round_n,
            "blocking_count": len(parsed["blocking_findings"]),
            "review_json": str(review_path),
            "implement_commit": implement_commit,
            "eviction_injected": bool(eviction_md),
        }

    output.write_text(text, encoding="utf-8")

    _io.emit(
        {
            "ok": True,
            "phase": phase,
            "seq": seq,
            "change_id": args.change_id,
            "output": str(output),
            "bytes": len(text.encode("utf-8")),
            "template_version": templates.TEMPLATE_VERSION,
            **meta_extra,
        }
    )


def spawn_prompt(args: argparse.Namespace) -> None:
    """``npc agent spawn-prompt --phase ... --change-id CID [...]``。

    生成给主 session 调 ``Agent(prompt=...)`` 使用的引导语字符串（含 prompt 文件
    绝对路径 + 可选 extension）。stdout JSON 含 ``prompt`` / ``prompt_file`` 两字段。
    """
    try:
        p = _paths.load_paths(args)
    except _paths.PathsError as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return

    try:
        state = read_state(p.state_json)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        _io.emit_error("env_missing", f"读取 STATE_JSON 失败：{e}", exit_code=3)
        return

    try:
        seq = _resolve_seq(state, args.change_id, args.seq)
        entry = _resolve_progress_entry(state, seq)
    except ValueError as e:
        _io.emit_error("state_inconsistent", str(e), exit_code=1)
        return

    phase = args.phase
    round_n = args.round_n
    if phase == "fix" and round_n is None:
        _io.emit_error("missing_round", "fix 阶段必须传 --round", exit_code=2)
        return

    base = Path(entry.get("base") or _paths.base_for(p, seq, args.change_id))

    if args.prompt_file:
        prompt_file = Path(args.prompt_file)
    else:
        try:
            prompt_file = _default_prompt_path(base, phase, round_n)
        except ValueError as e:
            _io.emit_error("invalid_args", str(e), exit_code=2)
            return

    if not prompt_file.is_absolute():
        prompt_file = prompt_file.resolve()

    if not prompt_file.exists():
        _io.emit_error(
            "prompt_file_not_found",
            f"prompt 文件不存在：{prompt_file}（先跑 `npc agent prompt render`）",
            exit_code=3,
        )
        return

    extension_text: str | None = None
    if args.extension and args.extension_inline:
        _io.emit_error(
            "conflicting_args",
            "--extension 与 --extension-inline 互斥",
            exit_code=2,
        )
        return
    if args.extension:
        ext_path = Path(args.extension)
        if not ext_path.exists():
            _io.emit_error("extension_not_found", f"extension 文件不存在：{ext_path}", exit_code=3)
            return
        extension_text = ext_path.read_text(encoding="utf-8").strip()
    elif args.extension_inline:
        extension_text = args.extension_inline.strip()

    prompt_text = templates.render_spawn_prompt(
        phase=phase,
        change_id=args.change_id,
        prompt_file=str(prompt_file),
        extension=extension_text,
    )

    _telemetry.emit_agent_spawn(
        proj_key=p.proj_key,
        canonical_proj_key=p.canonical_proj_key,
        run_ts=p.run_ts,
        change_seq=seq,
        change_id=args.change_id,
        phase=phase,
        round_n=round_n,
        prompt_file=prompt_file,
        state_json=p.state_json,
    )

    _io.emit(
        {
            "ok": True,
            "phase": phase,
            "seq": seq,
            "change_id": args.change_id,
            "prompt": prompt_text,
            "prompt_file": str(prompt_file),
            "has_extension": extension_text is not None,
            "bytes": len(prompt_text.encode("utf-8")),
        }
    )


# ============================================================
# Timeout budget / record-timeout
# ============================================================


def _resolve_phase_entry(state: dict, seq: int, phase: str) -> tuple[dict, dict]:
    """返回 (progress_entry, phase_dict)。phase_dict 不存在时返回 ({})。"""
    progress = state.get("progress") or []
    if not (1 <= seq <= len(progress)):
        raise ValueError(f"seq={seq} 超出 progress 数组长度（total={len(progress)}）")
    entry = progress[seq - 1]
    phase_dict = (entry.get("phases") or {}).get(phase) or {}
    return entry, phase_dict


def _spec_timeout_state_path(p: _paths.Paths, change_id: str) -> Path:
    """spec_write/spec_fix 等未纳入 run progress 的 phase 的超时重试计数落盘路径。

    spec 生成/评审流水线与 STATE_JSON.progress 解耦（change 先于被纳入任何
    run 的 progress 数组，见 change ``spine-spec-writer`` design.md D5c）；
    但超时预算 MUST 复用既有的渐进退避算法，故独立于 STATE_JSON 之外单开
    一份按 change_id 分片的小文件，语义与 progress[].phases[phase] 等价。
    """
    return p.run_dir / f"spec-{change_id}" / "timeout_state.json"


def _read_spec_timeout_retries(path: Path, phase: str) -> int:
    if not path.is_file():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    phase_dict = (data or {}).get(phase) or {}
    return int(phase_dict.get("timeout_retries") or 0)


def _bump_spec_timeout_retries(path: Path, phase: str) -> int:
    data: dict = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8")) or {}
        except (OSError, json.JSONDecodeError):
            data = {}
    phase_dict = data.setdefault(phase, {})
    retries = int(phase_dict.get("timeout_retries") or 0) + 1
    phase_dict["timeout_retries"] = retries
    phase_dict["timeout_last_ts"] = _io.now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return retries


def timeout_budget(args: argparse.Namespace) -> None:
    """``npc agent timeout-budget (--seq N | --change ID) --phase X [--base N --mult F --max N]``。

    纯查询；不修改 state。返回 ``{timeout_sec, retries, exhausted, max_reached}``。
    主 session 在每次 Agent(...) 调用前先取一次预算，超时则调 ``record-timeout``，
    再下次 Agent 调用时再取——直到 ``exhausted=true`` 则放弃当前 change。

    ``--seq``：既有 implement/fix 路径，检索 STATE_JSON.progress。
    ``--change``：spec_write/spec_fix 路径，检索独立的按 change 分片文件
    （见 :func:`_spec_timeout_state_path`）——两者互斥，``--seq`` 优先。
    """
    try:
        p = _paths.load_paths(args)
    except _paths.PathsError as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return

    seq = getattr(args, "seq", None)
    change_id = getattr(args, "change_id", None)

    if seq is not None:
        try:
            state = read_state(p.state_json)
        except FileNotFoundError as e:
            _io.emit_error("state_not_found", str(e), exit_code=3)
            return
        try:
            _, phase_dict = _resolve_phase_entry(state, seq, args.phase)
        except ValueError as e:
            _io.emit_error("seq_out_of_range", str(e), exit_code=1)
            return
        retries = int(phase_dict.get("timeout_retries") or 0)
    elif change_id:
        retries = _read_spec_timeout_retries(
            _spec_timeout_state_path(p, change_id), args.phase
        )
    else:
        _io.emit_error("missing_args", "必须提供 --seq 或 --change 其一", exit_code=2)
        return

    base = int(args.base) if args.base is not None else TIMEOUT_BASE_SEC_DEFAULT
    mult = float(args.mult) if args.mult is not None else TIMEOUT_MULTIPLIER_DEFAULT
    max_sec = int(args.max_sec) if args.max_sec is not None else TIMEOUT_MAX_SEC_DEFAULT

    timeout_sec = _compute_budget(retries, base, mult, max_sec)
    _io.emit(
        {
            "ok": True,
            "seq": seq,
            "change": change_id,
            "phase": args.phase,
            "timeout_sec": timeout_sec,
            "retries": retries,
            "exhausted": _exhausted(retries),
            "max_reached": timeout_sec >= max_sec,
            "base_sec": base,
            "multiplier": mult,
            "max_sec": max_sec,
            "exhausted_at_retries": TIMEOUT_EXHAUSTED_AT_RETRIES,
        }
    )


def record_timeout(args: argparse.Namespace) -> None:
    """``npc agent record-timeout (--seq N | --change ID) --phase X``。

    递增该 phase 的 timeout_retries 并写 timeout_last_ts。返回新的预算。

    change change-wall-clock-budget（design D10，round-1 修复 F1）：`--seq` 路径下，
    若该 phase 当前处于 in-progress（由 `_do_phase_enter` 写入），本次超时
    以确定性方式关闭该 attempt——写入 status=failed / done_at / duration_ms
    （= now - started_ms），保留 attempt / prior_attempts_duration_ms 字段不变。
    这样无论后续是"回到 3a 重派"（`_do_phase_enter` 据此把本次 duration_ms
    滚存进新 attempt 的 prior_attempts_duration_ms）还是耗尽收敛（该记录本身
    即为最终已结束 attempt），累计墙钟预算查询都不会漏算本次已耗用时长。

    round-2 修复 F2（同一 phase 内连续多次超时不重新 phase-enter）：fix 内层
    重试循环（spine-run.md 475-488）第一次超时后把 phase 关闭为 failed，
    第 2～N 次超时并不会重新 `_do_phase_enter`，只在同一份已 failed 的
    phase_dict 上再次调用本函数。此时若仍只看 `status == "in-progress"`，
    第 2 次起的超时只会递增 `timeout_retries`、不再结算任何时长——那段"关闭
    上一次 attempt 之后、到本次超时为止"的真实耗时会被永久遗漏；若最终
    `record_fix`/`_ensure_phase_in_progress` 重开该 phase，又会以第一次
    关闭时的 `duration_ms` 为唯一贡献值，与实际总耗时不符。修复：把已关闭的
    `duration_ms` 滚存进 `prior_attempts_duration_ms`，以上一次关闭时刻
    （`done_ms`/`done_at`）为新起点重新计时——保证连续多次超时里，每一段
    真实耗用的时长都恰好被计入一次（不遗漏、不重复），语义与 `_do_phase_enter`
    的跨 attempt 滚存完全对称。

    round-2 修复 F3：本函数产生的失败终态（无论首次关闭还是链式关闭）都必须
    经过与 `_do_phase_exit` 相同的结算观测入口 `_run_budget_settlement_observation_safely`
    ——否则若本次超时恰好令累计时长跨过预算且同时耗尽（不再有下一次
    `budget-check`），永远不会产出 `phase.budget_exceeded(checkpoint=phase-exit-settlement)`
    记录，超时路径上的预算跨线将完全不可观察。该结算观测函数自身已是纯观测、
    永不抛出异常（design D13），可安全在 state 落盘成功后直接调用。
    """
    try:
        p = _paths.load_paths(args)
    except _paths.PathsError as e:
        _io.emit_error("env_missing", str(e), exit_code=3)
        return

    base = int(args.base) if args.base is not None else TIMEOUT_BASE_SEC_DEFAULT
    mult = float(args.mult) if args.mult is not None else TIMEOUT_MULTIPLIER_DEFAULT
    max_sec = int(args.max_sec) if args.max_sec is not None else TIMEOUT_MAX_SEC_DEFAULT
    seq = getattr(args, "seq", None)
    change_id = getattr(args, "change_id", None)
    phase = args.phase

    if seq is not None:
        captured: dict = {}

        def mutate(state: dict) -> None:
            progress = state.get("progress") or []
            if not (1 <= seq <= len(progress)):
                raise ValueError(f"seq={seq} 超出 progress 数组长度（total={len(progress)}）")
            entry = progress[seq - 1]
            phases = entry.setdefault("phases", {})
            phase_dict = phases.setdefault(phase, {})
            retries = int(phase_dict.get("timeout_retries") or 0) + 1
            now_iso = _io.now_iso()
            now_ms = _io.now_ms()
            status = phase_dict.get("status")
            if status == "in-progress":
                # 确定性关闭当前 in-progress attempt（round-1 修复 F1）：不关闭会
                # 导致该记录永久停留在 in-progress、duration_ms 缺失——无论下一步
                # 是重派（丢失本次已耗用时长）还是耗尽收敛（留下无 duration 的悬空
                # 记录）。
                started_ms = phase_dict.get("started_ms")
                duration_ms = (
                    max(0, now_ms - int(started_ms))
                    if started_ms is not None
                    else None
                )
                phase_dict["status"] = "failed"
                phase_dict["done_at"] = now_iso
                phase_dict["done_ms"] = now_ms
                phase_dict["duration_ms"] = duration_ms
                phase_dict["reason"] = "timeout"
            elif status == "failed" and phase_dict.get("reason") == "timeout":
                # round-2 修复 F2：同一 phase 在两次 record-timeout 之间未被重新
                # `_do_phase_enter`（fix 内层循环 continue 重派，不推进 N），说明
                # 上一次超时关闭的 attempt 之后又发起了一次真实 respawn，这次调用
                # 才是它的关闭点。把上一段已关闭的 duration_ms 滚存进
                # prior_attempts_duration_ms，再以上一次关闭时刻为新起点计算这一
                # 段的真实耗时——每段真实耗时恰好计入一次，不遗漏也不重复。
                prior_ms = int(phase_dict.get("prior_attempts_duration_ms") or 0)
                prev_duration = phase_dict.get("duration_ms")
                if prev_duration is not None:
                    prior_ms += int(prev_duration)
                ref_ms = phase_dict.get("done_ms")
                if ref_ms is None:
                    ref_ms = _pipeline._iso_to_ms(phase_dict.get("done_at"))
                duration_ms = (
                    max(0, now_ms - int(ref_ms)) if ref_ms is not None else None
                )
                phase_dict["prior_attempts_duration_ms"] = prior_ms
                phase_dict["done_at"] = now_iso
                phase_dict["done_ms"] = now_ms
                phase_dict["duration_ms"] = duration_ms
                # status/reason 保持 failed/timeout 不变
            phase_dict["timeout_retries"] = retries
            phase_dict["timeout_last_ts"] = now_iso
            captured["retries"] = retries
            captured["change_id"] = entry.get("change_id")

        try:
            update_state(p.state_json, p.state_md, mutate)
        except ValueError as e:
            _io.emit_error("seq_out_of_range", str(e), exit_code=1)
            return
        except FileNotFoundError as e:
            _io.emit_error("state_not_found", str(e), exit_code=3)
            return
        retries = captured["retries"]
        # round-2 修复 F3：本次若关闭/滚存了一次失败终态（无论上面走的是
        # in-progress 首次关闭还是同状态链式关闭），都必须经过与 `_do_phase_exit`
        # 相同的结算观测入口，否则超时路径上的预算跨线永远不可观察（design
        # D11/D13）。该函数自身纯观测、不抛异常、不改变本函数的返回值/副作用。
        change_id_for_settlement = captured.get("change_id")
        if change_id_for_settlement:
            _pipeline._run_budget_settlement_observation_safely(
                p, seq, phase, change_id_for_settlement
            )
    elif change_id:
        retries = _bump_spec_timeout_retries(_spec_timeout_state_path(p, change_id), phase)
    else:
        _io.emit_error("missing_args", "必须提供 --seq 或 --change 其一", exit_code=2)
        return

    next_budget = _compute_budget(retries, base, mult, max_sec)
    _io.emit(
        {
            "ok": True,
            "seq": seq,
            "change": change_id,
            "phase": phase,
            "retries": retries,
            "next_timeout_sec": next_budget,
            "exhausted": _exhausted(retries),
            "max_reached": next_budget >= max_sec,
        }
    )
