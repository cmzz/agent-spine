"""Provider-specific CLI event normalization. Only designated records carry usage."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Reply:
    output: str = ""
    failure: str = ""
    incomplete: bool = False
    models: set[str] = field(default_factory=set)
    billing: list[dict] = field(default_factory=list)
    session: str = ""
    # Observations only. Neither a board access nor a parent completion attests
    # to bidirectional delivery, descendant termination, or inclusive billing.
    children: set[str] = field(default_factory=set)
    board_seen: bool = False
    delegation_seen: bool = False


def decode(protocol: str, text: str) -> Reply:
    reply = Reply()
    try:
        obj = json.loads(text)
        records = obj if isinstance(obj, list) else [obj]
    except ValueError:
        records = []
        for line in text.splitlines():
            if line.strip().startswith("{"):
                try:
                    records.append(json.loads(line))
                except ValueError:
                    reply.incomplete = True
    parts: dict[str, dict] = {}
    messages: list[str] = []
    for event in records:
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if protocol == "agy":
            call = event.get("tool_call") or event.get("tool")
            if kind in ("tool_call", "tool", "tool_use"):
                name = call.get("name") if isinstance(call, dict) else event.get("name") or call
                reply.board_seen |= name in ("read_board", "swarm_wait", "write_board")
                reply.delegation_seen |= reply.board_seen or name == "spawn_agent"
            if kind in ("result", "complete", "done") and isinstance(event.get("result"), dict):
                # Only the native terminal envelope is a source of usage.
                result = event["result"]
                if any(
                    str(record.get("status", "")).lower() not in ("", "success")
                    or record.get("is_error") is True
                    or record.get("error")
                    for record in (event, result)
                ):
                    reply.failure = "worker_reported_failure"
                event = {
                    **event,
                    **result,
                    "type": "result",
                    "result": result.get("response"),
                }
        if kind in ("debug", "log", "progress", "tool", "tool_result"):
            continue
        # A failed result can still identify the actual model and carry a bill.
        failed = kind in ("error", "turn.failed") or event.get("is_error") is True
        if failed:
            reply.failure = "worker_reported_failure"
        if kind in ("thread.started", "session.started", "system", "result"):
            reply.session = str(
                event.get("thread_id") or event.get("session_id") or reply.session
            )
        if kind in (
            "system",
            "result",
            "session.started",
            "turn.completed",
            "error",
            "turn.failed",
            "complete",
            "done",
            "thread.started",
            None,
        ):
            if isinstance(event.get("model"), str):
                reply.models.add(event["model"])
        if protocol == "claude" and isinstance(event.get("modelUsage"), dict):
            reply.models.update(event["modelUsage"])
        if protocol == "codex":
            item = event.get("item")
            if (kind == "item.completed" and isinstance(item, dict)
                    and item.get("type") == "collab_tool_call" and item.get("tool") == "spawn_agent"
                    and item.get("status") == "completed"):
                reply.delegation_seen = True
                ids = item.get("receiver_thread_ids")
                if isinstance(ids, list):
                    reply.children.update(x for x in ids if isinstance(x, str) and x)
            if (
                kind == "item.completed"
                and isinstance(item, dict)
                and item.get("type") == "agent_message"
            ):
                reply.output = str(item.get("text", ""))
            if kind != "turn.completed":
                continue
            # A single exec is a single user turn. Replayed cumulative events replace prior ones.
            key = str(event.get("turn_id") or event.get("request_id") or "turn")
        elif protocol == "opencode":
            item = event.get("part")
            if not isinstance(item, dict):
                continue
            reply.session = str(event.get("sessionID") or reply.session)
            if item.get("modelID"):
                reply.models.add(str(item["modelID"]))
            if kind == "text":
                messages.append(str(item.get("text", "")))
            if kind != "step_finish":
                continue
            usage = item.get("tokens")
            key = str(item.get("id") or event.get("id") or "")
            if not key or not isinstance(usage, dict):
                reply.incomplete = True
                continue
            cache = usage.get("cache") or {}
            if not isinstance(cache, dict):
                reply.incomplete = True
                continue
            event = {
                "usage": {
                    "input_tokens": usage.get("input"),
                    "cache_read_input_tokens": cache.get("read", 0),
                    "cache_creation_input_tokens": cache.get("write", 0),
                    "output_tokens": usage.get("output"),
                }
            }
        else:
            if event.get("role") == "assistant" or kind == "assistant":
                msg = event.get("message", event)
                content = msg.get("content") if isinstance(msg, dict) else None
                if isinstance(content, list):
                    content = "".join(
                        str(x.get("text", "")) for x in content if isinstance(x, dict)
                    )
                if isinstance(content, str):
                    reply.output = content
            if kind not in ("result", "complete", "done", None):
                continue
            if kind is None and any(x in event for x in ("role", "tool_call_id")):
                continue
            result = event.get("result", event.get("response", event.get("output")))
            if isinstance(result, str):
                reply.output = result
            if event.get("status") in ("failed", "cancelled", "error") or event.get(
                "error"
            ):
                reply.failure = "worker_reported_failure"
            key = "total"
        parts[key] = event
    reply.billing = list(parts.values())
    if messages:
        reply.output = "".join(messages)
    if (
        not records
        and text
        and protocol
        not in ("codex", "opencode", "claude", "qwen", "kimi", "qoder", "agy")
    ):
        reply.output = text
    return reply


class LostLease(Exception):
    pass


def monitored_run(
    cmd: list[str],
    *,
    timeout: float,
    input: str | None,
    progress: Callable[[], bool] | None,
    **kwargs: Any,
) -> subprocess.CompletedProcess:
    """A disappearing owner must not leave an editable CLI or descendant running."""
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        text=True,
        errors="replace",
        **kwargs,
    )
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                stdout, stderr = proc.communicate(
                    input=input, timeout=min(remaining, 1) if progress else remaining
                )
                return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                input = None
                if time.monotonic() >= deadline:
                    raise
                if progress:
                    try:
                        valid = progress()
                    except Exception as exc:
                        raise LostLease from exc
                    if not valid:
                        raise LostLease
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()
