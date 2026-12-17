"""Vendor-agnostic multi-engine & Chinese/open-source model router for Spine 3.2.

Decouples Spine from any single subscription (Claude Code / Codex / Cursor) by
supporting:
1. Direct OpenAI-compatible HTTP models (DeepSeek, Qwen, MiMo, GLM, Kimi,
   MiniMax, local Ollama/vLLM, or custom endpoints).
2. External coding CLIs (claude, codex, opencode, dsh/DeepSeek Harness, aider,
   or custom shell commands).

Enforces Constitution v3 Invariant 1 (cross-vendor Generator != Verifier) and
Invariant 4 (cost-tiered routing with hard USD estimation).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from . import cli_events, worker_commands


class RouterError(Exception):
    """Base error for routing / adapter execution."""


class CrossVendorViolationError(RouterError):
    """Raised when generator and verifier resolve to the same vendor."""


@dataclass(frozen=True)
class ModelProfile:
    """Configuration for a single execution or verification backend."""

    name: str
    vendor: str
    adapter: str  # 'openai_compat' | 'cli' | 'handoff'
    tier: str  # 'cheap' | 'mid' | 'premium' | 'local'
    model: str
    input_usd_per_1m: float
    output_usd_per_1m: float
    base_url: str = ""
    api_key_env: str = ""
    cli_bin: str = ""
    cli_args: tuple[str, ...] = field(default_factory=tuple)
    cached_input_usd_per_1m: float | None = None
    passthrough_env: tuple[str, ...] = field(default_factory=tuple)

    protocol: str = ""  # CLI event dialect; resolved from binary if omitted
    transport: str = ""  # stdin or argv
    provider: str = ""  # T3 provider id
    tool_mode: str = "tools"  # tools or text
    max_tokens_param: str = "max_tokens"
    temperature: float | None = 0.2
    reservation_usd: float | None = None  # soft, opaque CLI usage only

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "cli_args": list(self.cli_args), "passthrough_env": list(self.passthrough_env)}


@dataclass(frozen=True)
class ExecutionResult:
    """Normalized result returned by any CLI or HTTP worker adapter.

    ``actual_usd=None`` signals that a remote/CLI request was dispatched but
    its real cost is unknown (e.g., timeout/network abort), instructing the
    store to conservatively retain the pre-dispatch reservation.
    """

    ok: bool
    output: str
    exit_code: int
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    actual_usd: float | None = None
    error: str = ""
    dispatched: bool = True
    cached_input_tokens: int = 0
    uncertain: bool = False
    usage_source: str = ""
    session_id: str = ""
    identity_drift: bool = False

    def __post_init__(self) -> None:
        # Rejection is authoritative even if a transport concurrently reports
        # an auth/permission warning, an overrun, a timeout or a nonzero exit.
        # Preserve the daemon's existing error contract and all accounting data.
        if self.identity_drift or self.error == "model_identity_drift":
            object.__setattr__(self, "identity_drift", True)
            object.__setattr__(self, "error", "model_identity_drift")
            object.__setattr__(self, "ok", False)


BUILTIN_PROFILES: dict[str, ModelProfile] = {
    # --- Chinese & Open-Source Direct API (OpenAI-compatible) ---
    "deepseek": ModelProfile(
        name="deepseek",
        vendor="deepseek",
        adapter="openai_compat",
        tier="cheap",
        model="deepseek-chat",
        base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
        input_usd_per_1m=0.27,
        output_usd_per_1m=1.10,
    ),
    "deepseek-r1": ModelProfile(
        name="deepseek-r1",
        vendor="deepseek",
        adapter="openai_compat",
        tier="mid",
        model="deepseek-reasoner",
        base_url="https://api.deepseek.com/v1",
        api_key_env="DEEPSEEK_API_KEY",
        input_usd_per_1m=0.55,
        output_usd_per_1m=2.19,
    ),
    "qwen": ModelProfile(
        name="qwen",
        vendor="alibaba",
        adapter="openai_compat",
        tier="cheap",
        model="qwen3-coder-plus",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key_env="DASHSCOPE_API_KEY",
        input_usd_per_1m=0.35,
        output_usd_per_1m=1.40,
    ),
    "mimo": ModelProfile(
        name="mimo",
        vendor="xiaomi",
        adapter="openai_compat",
        tier="cheap",
        model="mimo-v2.5-pro",
        base_url="https://api.xiaomimimo.com/v1",
        api_key_env="MIMO_API_KEY",
        input_usd_per_1m=0.20,
        output_usd_per_1m=0.80,
    ),
    "glm": ModelProfile(
        name="glm",
        vendor="zhipu",
        adapter="openai_compat",
        tier="cheap",
        model="glm-4.7",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key_env="ZHIPU_API_KEY",
        input_usd_per_1m=0.30,
        output_usd_per_1m=1.20,
    ),
    "kimi": ModelProfile(
        name="kimi",
        vendor="moonshot",
        adapter="openai_compat",
        tier="cheap",
        model="kimi-k2.5",
        base_url="https://api.moonshot.cn/v1",
        api_key_env="MOONSHOT_API_KEY",
        input_usd_per_1m=0.45,
        output_usd_per_1m=1.80,
    ),
    "minimax": ModelProfile(
        name="minimax",
        vendor="minimax",
        adapter="openai_compat",
        tier="cheap",
        model="MiniMax-M2",
        base_url="https://api.minimax.chat/v1",
        api_key_env="MINIMAX_API_KEY",
        input_usd_per_1m=0.30,
        output_usd_per_1m=1.20,
    ),
    "ollama": ModelProfile(
        name="ollama",
        vendor="local-ollama",
        adapter="openai_compat",
        tier="local",
        model="qwen3-coder:32b",
        base_url="http://127.0.0.1:11434/v1",
        api_key_env="",
        input_usd_per_1m=0.0,
        output_usd_per_1m=0.0,
    ),
    # Generic GPT needs a model and prices; API syntax does not imply a rate.
    "gpt": ModelProfile(
        name="gpt", vendor="openai", adapter="openai_compat", tier="premium",
        model="", base_url="https://api.openai.com/v1", api_key_env="OPENAI_API_KEY",
        max_tokens_param="max_completion_tokens", temperature=None,
        input_usd_per_1m=0, output_usd_per_1m=0,
    ),
    # Soft reservations are accounting limits, never vendor tariff claims.
    "agy": ModelProfile(
        name="agy", vendor="google", adapter="cli", tier="premium",
        model="gemini-4-neon-high", cli_bin="agy",
        cli_args=("--mode", "accept-edits", "--sandbox", "--output-format", "json", "--print"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
    ),
    "qoder": ModelProfile(
        name="qoder", vendor="qoder", adapter="cli", tier="mid",
        model="", cli_bin="qoder", cli_args=("--permission-mode", "accept_edits", "--output-format", "json", "-p"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
        passthrough_env=("QODER_PERSONAL_ACCESS_TOKEN",),
    ),
    "qwen-code": ModelProfile(
        name="qwen-code", vendor="alibaba", adapter="cli", tier="cheap",
        model="qwen3-coder-plus", cli_bin="qwen", cli_args=("--approval-mode", "auto-edit", "--output-format", "json", "-p"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
        passthrough_env=("DASHSCOPE_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"),
    ),
    "kimi-code": ModelProfile(
        name="kimi-code", vendor="moonshot", adapter="cli", tier="mid",
        model="kimi-code", cli_bin="kimi", cli_args=("--output-format", "stream-json", "-p"),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
        passthrough_env=("KIMI_CODE_API_KEY",),
    ),
    "zcode": ModelProfile(
        name="zcode", vendor="zhipu", adapter="handoff", tier="mid", model="glm-5.4",
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
    ),
    "t3code": ModelProfile(
        name="t3code", vendor="t3", adapter="cli", tier="premium",
        model="", cli_bin="t3", protocol="t3", transport="stdin", passthrough_env=("T3CODE_HOME",),
        input_usd_per_1m=0, output_usd_per_1m=0, reservation_usd=0.5,
    ),
    # --- Vendor-Agnostic Coding CLIs ---
    "claude": ModelProfile(
        name="claude",
        vendor="anthropic",
        adapter="cli",
        tier="premium",
        model="claude-sonnet-4-6",
        cli_bin="claude",
        cli_args=("-p", "--output-format", "json"),
        input_usd_per_1m=3.0,
        output_usd_per_1m=15.0,
        cached_input_usd_per_1m=0.30,
        passthrough_env=("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR"),
    ),
    "codex": ModelProfile(
        name="codex",
        vendor="openai",
        adapter="cli",
        tier="premium",
        model="gpt-6.3-astra",
        cli_bin="codex",
        cli_args=("exec", "--json", "--sandbox", "workspace-write", "-"),
        input_usd_per_1m=2.5,
        output_usd_per_1m=10.0,
        cached_input_usd_per_1m=0.625,
        passthrough_env=("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME"),
    ),
    "opencode": ModelProfile(
        name="opencode",
        vendor="opencode",
        adapter="cli",
        tier="cheap",
        model="opencode-default",
        cli_bin="opencode",
        cli_args=("run", "--format", "json"),
        input_usd_per_1m=0.50,
        output_usd_per_1m=2.00,
        passthrough_env=(
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "DEEPSEEK_API_KEY",
            "DASHSCOPE_API_KEY",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
        ),
    ),
    "dsh": ModelProfile(
        name="dsh",
        vendor="deepseek",
        adapter="cli",
        tier="cheap",
        model="deepseek-harness",
        cli_bin="dsh",
        cli_args=("--profile", "headless"),
        transport="stdin",
        input_usd_per_1m=0.30,
        output_usd_per_1m=1.20,
        passthrough_env=("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL"),
    ),
    "aider": ModelProfile(
        name="aider",
        vendor="aider",
        adapter="cli",
        tier="cheap",
        model="aider-default",
        cli_bin="aider",
        cli_args=("--no-auto-commits", "--message"),
        input_usd_per_1m=0.50,
        output_usd_per_1m=2.00,
        passthrough_env=("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY"),
    ),
}


def load_profiles(config_path: Path | None = None) -> dict[str, ModelProfile]:
    """Load built-in profiles merged with optional TOML overrides."""
    profiles = dict(BUILTIN_PROFILES)
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(config_path)
    else:
        candidates.extend(
            [
                Path.cwd() / ".npc" / "v3-router.toml",
                Path.home() / ".config" / "npc" / "v3-router.toml",
            ]
        )
    for path in candidates:
        if not path.is_file():
            continue
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        for name, raw in (data.get("profiles") or {}).items():
            if not isinstance(raw, dict):
                continue
            previous = profiles.get(name)
            if previous is None:
                previous = ModelProfile(name, name, str(raw.get("adapter", "openai_compat")),
                                        "cheap", "", 0.0, 0.0)
            changes = {k: v for k, v in raw.items() if k in previous.to_dict() and k != "name"}
            for key in ("cli_args", "passthrough_env"):
                if key in changes:
                    if not isinstance(changes[key], list) or not all(isinstance(x, str) for x in changes[key]):
                        raise RouterError(f"{name}.{key} must be an array of strings")
                    changes[key] = tuple(changes[key])
            for key in ("input_usd_per_1m", "output_usd_per_1m", "cached_input_usd_per_1m", "reservation_usd", "temperature"):
                if key in changes:
                    if key == "temperature" and changes[key] == "omit":
                        changes[key] = None
                        continue
                    if type(changes[key]) not in (int, float) or not math.isfinite(changes[key]) or changes[key] < 0:
                        raise RouterError(f"{name}.{key} must be a non-negative finite number")
            for key, value in changes.items():
                if isinstance(getattr(previous, key), str) and not isinstance(value, str):
                    raise RouterError(f"{name}.{key} must be a string")
            profiles[name] = replace(previous, **changes)
        break
    return profiles


def load_goal_profiles(repo_root: str | Path) -> dict[str, ModelProfile]:
    """A daemon may serve many repositories. Never resolve a goal from its launch CWD."""
    project = Path(repo_root) / ".npc" / "v3-router.toml"
    user = Path.home() / ".config" / "npc" / "v3-router.toml"
    return load_profiles(project if project.is_file() else user)


def resolve_profile(name: str, profiles: dict[str, ModelProfile] | None = None) -> ModelProfile:
    catalog = profiles if profiles is not None else load_profiles()
    name = {"cc": "claude", "claude-code": "claude", "antigravity": "agy",
            "kimicode": "kimi-code", "qwencode": "qwen-code", "t3": "t3code"}.get(name.lower(), name)
    if name not in catalog:
        raise RouterError(f"unknown model/tool profile: {name!r}")
    return catalog[name]


def _is_valid_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url or "")
        _ = parsed.port
    except ValueError:
        return False
    return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
            and not any((parsed.username, parsed.password, parsed.query, parsed.fragment)))


_AGGREGATOR_VENDORS = {"opencode", "aider", "qoder", "t3"}

_KNOWN_CANONICAL_VENDORS = {
    "deepseek",
    "alibaba",
    "openai",
    "anthropic",
    "xiaomi",
    "zhipu",
    "moonshot",
    "minimax",
    "local-ollama",
    "google",
}

_MODEL_VENDOR_PREFIXES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("deepseek",), "deepseek"),
    (("alibaba", "dashscope", "qwen", "tongyi"), "alibaba"),
    (("openai", "gpt-", "o1", "o3", "o4", "codex"), "openai"),
    (("anthropic", "claude"), "anthropic"),
    (("xiaomi", "mimo"), "xiaomi"),
    (("zhipu", "glm", "bigmodel", "zai", "z.ai"), "zhipu"),
    (("google", "gemini"), "google"),
    (("moonshot", "kimi"), "moonshot"),
    (("minimax",), "minimax"),
    (("ollama", "local-ollama"), "local-ollama"),
)


def is_aggregator_profile(profile: ModelProfile) -> bool:
    """Return True if profile wraps a multi-provider aggregator CLI (by vendor OR binary name)."""
    raw_vendor = profile.vendor.strip().lower()
    bin_name = Path(profile.cli_bin or "").name.strip().lower()
    return bool({raw_vendor, bin_name, profile.protocol} & _AGGREGATOR_VENDORS)


def _canonicalize_vendor_token(token: str) -> str | None:
    t = (token or "").strip().lower()
    if not t:
        return None
    for prefixes, canonical in _MODEL_VENDOR_PREFIXES:
        if any(t == px or t.startswith(px) for px in prefixes):
            return canonical
    return None


def _model_args(args: tuple[str, ...]) -> list[str]:
    options = args[:args.index("--")] if "--" in args else args
    values = []
    for idx, arg in enumerate(options):
        if arg in ("--model", "-m") and idx + 1 < len(options):
            values.append(options[idx + 1].strip())
        elif arg.startswith("--model="):
            values.append(arg.split("=", 1)[1].strip())
    return values


def infer_underlying_vendor(profile: ModelProfile) -> str | None:
    """Infer the upstream behind the actual model selection, not the product."""
    raw_vendor = profile.vendor.strip().lower()
    agg = is_aggregator_profile(profile)
    candidates = [c.lower() for c in _model_args(profile.cli_args)]
    m_name = profile.model.strip().lower()
    if m_name and m_name not in ("opencode-default", "aider-default", "default", profile.name.strip().lower()):
        candidates.append(m_name)
    for item in candidates:
        parts = [p for p in item.replace(":", "/").split("/") if p]
        for token in reversed(parts):
            canon = _canonicalize_vendor_token(token)
            if canon:
                return canon

    if agg and (not candidates or candidates[0] in ("auto", "router-auto", "default")):
        return None
    if not agg:
        return _canonicalize_vendor_token(raw_vendor)
    # Aggregator binary with no --model/model match: only accept raw_vendor if it was explicitly set to a known vendor
    if raw_vendor not in _AGGREGATOR_VENDORS:
        canon_v = _canonicalize_vendor_token(raw_vendor)
        if canon_v in _KNOWN_CANONICAL_VENDORS:
            return canon_v
    return None


def profile_is_paid(profile: ModelProfile) -> bool:
    """Return True if any pricing dimension (uncached input, cached input, or output) is positive."""
    return (
        (profile.reservation_usd or 0) > 0
        or profile.input_usd_per_1m > 0
        or profile.output_usd_per_1m > 0
        or (profile.cached_input_usd_per_1m is not None and profile.cached_input_usd_per_1m > 0)
    )


def _max_input_usd_per_1m(profile: ModelProfile) -> float:
    if profile.cached_input_usd_per_1m is not None and math.isfinite(profile.cached_input_usd_per_1m):
        return max(profile.input_usd_per_1m, profile.cached_input_usd_per_1m)
    return profile.input_usd_per_1m


def _protocol(profile: ModelProfile) -> str:
    return profile.protocol or (Path(profile.cli_bin).name if profile.adapter == "cli" else profile.adapter)


def _model(profile: ModelProfile) -> str:
    args = _model_args(profile.cli_args)
    return args[0] if args else profile.model


def canonical_profile_identity(profile: ModelProfile) -> str:
    """Wire format is also the representation stored on pre-3.2 attempts."""
    vendor = infer_underlying_vendor(profile) or "unpinned-aggregator"
    if profile.adapter == "openai_compat":
        try:
            parsed = urllib.parse.urlsplit(profile.base_url.strip())
            host = (parsed.hostname or "").lower()
            if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
                host = "loopback"
            port = parsed.port
            if (parsed.scheme, port) in (("https", 443), ("http", 80)):
                port = None
            endpoint = ("host:" + host + (f":{port}" if port else "")) if host else ""
        except ValueError:
            endpoint = ""
    else:
        endpoint = Path(profile.cli_bin).name.lower()
    return f"{vendor}|{profile.adapter}|{endpoint}|{_model(profile).lower()}"


def identities_conflict(gen_ident: str, ver_profile: ModelProfile) -> bool:
    if not gen_ident:  # older attempts have no identity column
        return False
    gen = gen_ident.lower().split("|")
    ver = canonical_profile_identity(ver_profile).split("|")
    blocked = _AGGREGATOR_VENDORS | {"unpinned-aggregator"}
    if gen[0] in blocked or ver[0] in blocked:
        return True
    if (_canonicalize_vendor_token(gen[0]) or gen[0]) == ver[0]:
        return True
    return len(gen) >= 3 and bool(gen[2]) and gen[1:3] == ver[1:3]


def assert_cross_vendor(
    generator_name: str,
    verifier_name: str,
    profiles: dict[str, ModelProfile] | None = None,
) -> tuple[ModelProfile, ModelProfile]:
    """Enforce Constitution v3 Invariant 1: Generator upstream != Verifier upstream."""
    gen = resolve_profile(generator_name, profiles)
    ver = resolve_profile(verifier_name, profiles)
    for role, prof in (("Generator", gen), ("Verifier", ver)):
        if is_aggregator_profile(prof) and infer_underlying_vendor(prof) is None:
            raise CrossVendorViolationError(
                f"{role} profile ({prof.name}) wraps a multi-provider aggregator ({prof.cli_bin or prof.vendor}) "
                "without a pinned underlying model vendor; configure explicit vendor or --model <vendor>/<model> "
                "in v3-router.toml so cross-vendor isolation can be verified."
            )
    if identities_conflict(canonical_profile_identity(gen), ver):
        raise CrossVendorViolationError(
            f"Generator ({gen.name}) and Verifier ({ver.name}) share upstream identity "
            "by model, endpoint or binary. Cross-vendor isolation is mandatory."
        )
    return gen, ver


def estimate_cost_usd(
    profile: ModelProfile,
    input_tokens: int,
    output_tokens: int,
    *,
    cached_input_tokens: int = 0,
) -> float:
    if not (math.isfinite(profile.input_usd_per_1m) and math.isfinite(profile.output_usd_per_1m)):
        raise RouterError(f"profile {profile.name!r} has non-finite pricing")
    if profile.input_usd_per_1m < 0 or profile.output_usd_per_1m < 0:
        raise RouterError(f"profile {profile.name!r} has negative pricing")
    cached_rate = profile.input_usd_per_1m
    if profile.cached_input_usd_per_1m is not None:
        if not math.isfinite(profile.cached_input_usd_per_1m) or profile.cached_input_usd_per_1m < 0:
            raise RouterError(f"profile {profile.name!r} has invalid cached_input_usd_per_1m")
        cached_rate = profile.cached_input_usd_per_1m
    tot_in = max(0, int(input_tokens))
    cached_in = min(tot_in, max(0, int(cached_input_tokens)))
    uncached_in = tot_in - cached_in
    in_cost = (uncached_in / 1_000_000.0) * profile.input_usd_per_1m + (cached_in / 1_000_000.0) * cached_rate
    out_cost = (max(0, int(output_tokens)) / 1_000_000.0) * profile.output_usd_per_1m
    return round(in_cost + out_cost, 6)


def estimate_max_reservation_usd(
    profile: ModelProfile,
    *,
    max_input_tokens: int = 80_000,
    max_output_tokens: int = 16_000,
) -> float:
    """Conservative upper-bound USD reservation before dispatching an attempt (covers cached_input_usd_per_1m too)."""
    if profile.reservation_usd is not None and profile.adapter in ("cli", "handoff"):
        if not math.isfinite(profile.reservation_usd) or profile.reservation_usd <= 0:
            raise RouterError("invalid CLI reservation")
        return profile.reservation_usd
    base_est = estimate_cost_usd(profile, max_input_tokens, max_output_tokens)
    if profile.cached_input_usd_per_1m is not None and profile.cached_input_usd_per_1m > profile.input_usd_per_1m:
        cached_est = estimate_cost_usd(
            profile, max_input_tokens, max_output_tokens, cached_input_tokens=max_input_tokens
        )
        return max(base_est, cached_est)
    return base_est


def _executable_stamp(profile: ModelProfile) -> tuple[str, int, int]:
    binary = shutil.which(profile.cli_bin) if profile.cli_bin else None
    if binary:
        try:
            st = Path(binary).stat()
            return os.path.abspath(binary), st.st_size, st.st_mtime_ns
        except OSError:
            pass
    return "", 0, 0


def profile_fingerprint(profile: ModelProfile) -> str:
    # Resolve paths and inputs, never API key values.
    obj = {"profile": profile.to_dict(), "binary": _executable_stamp(profile)}
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


_HELP_REQUIRED = {
    "claude": ("--print", "--model", "--output-format"),
    "codex": ("--json", "--model", "--sandbox"),
    "opencode": ("--format", "--model"),
    "agy": ("--print", "--model", "--output-format", "--sandbox"),
    "qoder": ("--print", "--model", "--output-format", "--permission-mode"),
    "qwen": ("--prompt", "--model", "--output-format", "--approval-mode"),
    "kimi": ("--prompt", "--model", "--output-format"),
    "t3": ("--provider", "--model", "--json"),
    "aider": ("--model", "--message"),
    "dsh": ("--profile",),
}


@lru_cache(maxsize=64)
def _probe(stamp: tuple[str, int, int], protocol: str, t3_home: str | None = None) -> str:
    if not stamp[0] or protocol not in _HELP_REQUIRED:
        return ""
    sub = {"codex": ["exec"], "opencode": ["run"], "t3": ["thread", "start"]}.get(protocol, [])
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "TMPDIR") if key in os.environ}
    # The npm launcher selects its installed runtime by T3CODE_HOME, even for --help.
    if protocol == "t3" and t3_home:
        env["T3CODE_HOME"] = t3_home
    try:
        proc = subprocess.run([stamp[0], *sub, "--help"], timeout=8, capture_output=True,
                              text=True, errors="replace", stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (proc.stdout + proc.stderr) if proc.returncode == 0 else ""


def supports_tool_free(profile: ModelProfile) -> bool:
    return profile.adapter == "openai_compat" and profile_allowed_for_budget_policy(profile, "hard")


def profile_allowed_for_budget_policy(profile: ModelProfile, budget_policy: str = "hard") -> bool:
    if budget_policy not in ("hard", "soft"):
        return False
    if profile.adapter == "openai_compat":
        if profile.reservation_usd is not None:
            return False
        if profile_is_paid(profile):
            return True
        return (profile.tier == "local" and not profile.api_key_env
                and _is_valid_http_url(profile.base_url)
                and urllib.parse.urlsplit(profile.base_url).hostname in ("127.0.0.1", "localhost", "::1"))
    if not profile_is_paid(profile) or profile.adapter not in ("cli", "handoff"):
        return False
    if budget_policy == "soft":
        return True
    # A flag being present in --help does not prove a provider-side ceiling.
    # Until a CLI can demonstrate hard enforcement, it requires explicit soft authorization.
    return False


def profile_issue(profile: ModelProfile, role: str) -> str:
    try:
        estimate_max_reservation_usd(profile)
    except RouterError as exc:
        return str(exc)
    if role not in ("worker", "generator", "planner", "reviewer", "verifier", "review", "replan", "handoff"):
        return "unknown role"
    if role in ("planner", "reviewer", "verifier", "review", "replan") and not supports_tool_free(profile):
        return "tool-free role requires a compatible HTTP profile"
    if profile.adapter == "handoff":
        return "" if role == "handoff" else "interactive handoff required"
    if role == "handoff":
        return "not a handoff profile"
    if role in ("worker", "generator") and profile.tool_mode != "tools":
        return "text-only worker cannot edit"
    if profile.adapter == "openai_compat":
        if not _is_valid_http_url(profile.base_url):
            return "invalid base_url"
        if profile.protocol not in ("", "chat_completions") or profile.base_url.rstrip("/").endswith("/responses"):
            return "unsupported protocol: Chat Completions required"
        if profile.max_tokens_param not in ("max_tokens", "max_completion_tokens"):
            return "unsupported output limit parameter"
    elif profile.adapter == "cli":
        if not profile.cli_bin or Path(profile.cli_bin).name in ("cc", "gpt"):
            return "missing or ambiguous executable"
        if profile.transport not in ("", "stdin", "argv"):
            return "invalid prompt transport"
        protocol = _protocol(profile)
        if protocol not in _HELP_REQUIRED:
            return "unsupported CLI protocol; declare an existing protocol"
        if protocol == "opencode" and not re.fullmatch(r"[^/\s]+/[^\s]+", _model(profile)):
            return "OpenCode requires provider/model"
        if protocol == "dsh" and (profile.model != "deepseek-harness" or "--profile" not in profile.cli_args):
            return "unverified dsh profile or model override"
        if protocol == "t3" and profile.cli_args:
            return "T3 uses provider and model, not cli_args"
        if protocol == "t3" and not profile.provider:
            return "T3 requires provider and model"
        args = _model_args(profile.cli_args)
        if len(args) > 1 or (args and profile.model not in ("", "router-auto", "default",
                                                             "opencode-default", "aider-default", *args)):
            return "conflicting model selection"
        if any(arg in ("plan", "--plan", "--read-only", "read-only") or arg.endswith("=plan")
               for arg in profile.cli_args):
            return "plan mode cannot edit files"
    else:
        return "unsupported adapter"
    if not _model(profile) or not infer_underlying_vendor(profile):
        return "missing upstream model binding"
    if not profile_allowed_for_budget_policy(profile, "soft"):
        return "missing paid rates or local proof"
    return ""


def check_profile_readiness(
    profile: ModelProfile, *, role: str = "worker", budget_policy: str | None = None,
) -> dict[str, Any]:
    """Separate installed, configured, usable and real-run certification."""
    protocol = _protocol(profile)
    stamp = _executable_stamp(profile)
    hard = profile_allowed_for_budget_policy(profile)
    reason = profile_issue(profile, role)
    state = "blocked" if reason else "ready"
    if profile.adapter == "handoff" and role != "handoff":
        state = "interactive"
    elif profile.adapter == "cli" and not stamp[0]:
        state, reason = "missing", f"CLI binary not found: {profile.cli_bin}"
    elif profile.adapter == "cli" and not reason and protocol in _HELP_REQUIRED:
        t3_home = (os.getenv("T3CODE_HOME")
                   if protocol == "t3" and "T3CODE_HOME" in profile.passthrough_env else None)
        help_text = _probe(stamp, protocol, t3_home)
        missing = [flag for flag in _HELP_REQUIRED[protocol] if flag not in help_text]
        if missing:
            reason, state = "unverified CLI options: " + ", ".join(missing), "unverified"
    if not reason and profile.api_key_env and not os.getenv(profile.api_key_env):
        state, reason = "blocked", f"missing required API key env var: {profile.api_key_env}"
    if not reason and budget_policy and not profile_allowed_for_budget_policy(profile, budget_policy):
        state, reason = "blocked", f"unsupported {budget_policy} budget policy"
    roles = ["worker"] if profile.tool_mode == "tools" else []
    if supports_tool_free(profile):
        roles += ["planner", "reviewer"]
    if profile.adapter == "handoff":
        roles = ["handoff"]
    return {
        "name": profile.name, "adapter": profile.adapter, "protocol": protocol,
        "ready": not reason, "detail": reason or "configured, live validation required",
        "state": state, "roles": roles, "hard_budget": hard, "live_verified": False,
        "upstream": infer_underlying_vendor(profile), "fingerprint": profile_fingerprint(profile),
        "transport": _transport(profile), "requested_model": _model(profile),
        "workspace": "isolated_worktree",
        "usage": ("reserved" if protocol == "t3" or profile.adapter == "handoff"
                  else ("chat_usage" if profile.adapter == "openai_compat" else protocol + "_events")),
        "cancellation": ("manual" if protocol == "t3" or profile.adapter == "handoff"
                         else ("deadline" if profile.adapter == "openai_compat" else "process_group")),
        "recovery": "thread" if protocol == "t3" else ("handoff" if profile.adapter == "handoff" else "checkpoint"),
    }


def _transport(profile: ModelProfile) -> str:
    if profile.adapter != "cli":
        return profile.adapter
    return profile.transport or ("stdin" if _protocol(profile) in ("codex", "claude", "t3") or "-" in profile.cli_args else "argv")


def dispatch_profile(
    profile: ModelProfile,
    *,
    prompt: str,
    cwd: Path,
    system_prompt: str = "",
    timeout_sec: int = 600,
    enable_tools: bool = True,
    max_budget_usd: float | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    http_opener: Callable[..., Any] = urllib.request.urlopen,
    progress_callback: Callable[[], bool] | None = None,
    attempt_id: str = "",
    session_path: Path | None = None,
) -> ExecutionResult:
    """Execute a prompt against either a CLI coding tool or an OpenAI-compatible HTTP endpoint."""
    role = "worker" if enable_tools else "planner"
    issue = profile_issue(profile, role)
    if not issue and profile.adapter == "cli" and runner is subprocess.run:
        status = check_profile_readiness(profile, role=role)
        issue = "" if status["ready"] else status["detail"]
    if issue:
        return ExecutionResult(False, "", 4, profile.name, profile.model, error=issue, actual_usd=0., dispatched=False)
    if profile.adapter == "cli":
        cli_prompt = f"{system_prompt.rstrip()}\n\n{prompt}" if system_prompt else prompt
        if _protocol(profile) == "t3":
            from .t3_worker import run_thread
            return run_thread(profile, cwd=cwd, attempt_id=attempt_id, session_path=session_path, prompt=cli_prompt,
                              timeout_sec=timeout_sec, max_budget_usd=max_budget_usd, runner=runner)
        return _dispatch_cli(
            profile,
            progress_callback=progress_callback,
            prompt=cli_prompt,
            cwd=cwd,
            timeout_sec=timeout_sec,
            runner=runner,
            max_budget_usd=max_budget_usd,
        )
    if profile.adapter == "openai_compat":
        return _dispatch_openai_compat(
            profile,
            prompt=prompt,
            cwd=cwd,
            system_prompt=system_prompt,
            timeout_sec=timeout_sec,
            http_opener=http_opener,
            enable_tools=enable_tools,
            max_budget_usd=max_budget_usd,
        )
    raise RouterError(f"unsupported adapter: {profile.adapter}")


def resume_t3(
    profile: ModelProfile, *, cwd: Path, attempt_id: str, session_path: Path,
    timeout_sec: float = 600, max_budget_usd: float | None = None, runner: Callable = subprocess.run,
) -> ExecutionResult:
    from .t3_worker import run_thread
    return run_thread(profile, cwd=cwd, attempt_id=attempt_id, session_path=session_path, prompt=None,
                      timeout_sec=timeout_sec, max_budget_usd=max_budget_usd, runner=runner)


def _scrubbed_worker_env(profile: ModelProfile) -> dict[str, str]:
    """Build a minimal scrubbed environment for CLI workers (no Spine DB/Oracle/unrelated secrets)."""
    safe_keys = (
        "PATH",
        "HOME",
        "USER",
        "LANG",
        "LC_ALL",
        "TERM",
        "TMPDIR",
        "SSH_AUTH_SOCK",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
    )
    env = {k: os.environ[k] for k in safe_keys if k in os.environ}
    if profile.api_key_env and not profile.api_key_env.startswith("SPINE_") and profile.api_key_env in os.environ:
        env[profile.api_key_env] = os.environ[profile.api_key_env]
    for extra_key in profile.passthrough_env:
        if extra_key and not extra_key.startswith("SPINE_") and extra_key in os.environ:
            env[extra_key] = os.environ[extra_key]
    return env


def _cli_requests_json_output(cli_args: tuple[str, ...]) -> bool:
    opt_args = cli_args[: cli_args.index("--")] if "--" in cli_args else cli_args
    for idx, arg in enumerate(opt_args):
        if arg in ("--json", "--format=json", "--output-format=json", "--output-format=stream-json"):
            return True
        if arg in ("--output-format", "--format", "-o") and idx + 1 < len(opt_args) and opt_args[idx + 1] in ("json", "stream-json"):
            return True
    return False


def _extract_cli_billing(
    profile: ModelProfile, raw_out: str, est_in: int, est_out: int, decoded: cli_events.Reply | None = None,
) -> tuple[int, int, int, float | None, float]:
    """Extract structured CLI usage/cost ONLY when cli_args explicitly requests JSON output.

    Returns ``(in_tokens, out_tokens, cached_in_tokens, exact_or_none_cost, min_known_cost)``.
    Handles both OpenAI/Codex format (``cached_input_tokens`` included inside ``input_tokens``)
    and Anthropic format (``cache_read_input_tokens`` reported separately from ``input_tokens``).
    When token split is ambiguous (e.g. ``total_tokens``-only without explicit ``total_cost_usd``),
    ``exact_or_none_cost`` is ``None`` so callers retain the conservative reservation unless
    ``min_known_cost`` already exceeds ``max_budget_usd``.
    """
    if not _cli_requests_json_output(profile.cli_args):
        is_paid_cli = profile_is_paid(profile)
        # Paid non-JSON CLIs have unmeasured token spend: retain reservation (exact_cost=None)
        # and report min_known_cost=0.0 so large stdout logs never fabricate a measured budget overrun.
        return est_in, est_out, 0, (None if is_paid_cli else 0.0), 0.0
    if not raw_out:
        return est_in, est_out, 0, (None if profile_is_paid(profile) else 0.0), 0.0

    decoded = decoded or cli_events.decode(_protocol(profile), raw_out)
    objs = decoded.billing
    truncated_jsonl = decoded.incomplete
    found_usage = False
    unresolved_ambiguity = truncated_jsonl
    sum_in = 0
    sum_out = 0
    sum_cached = 0
    min_extra_usd = 0.0
    explicit_cost: float | None = None
    cost_after_last_tc = 0.0
    for obj in objs:
        obj_ambiguous = False
        obj_usage_cost = 0.0
        if "usage" in obj and not isinstance(obj.get("usage"), dict):
            obj_ambiguous = True
        cli_usage = obj.get("usage")
        if isinstance(cli_usage, dict):
            u_in = (
                cli_usage.get("input_tokens")
                if cli_usage.get("input_tokens") is not None
                else cli_usage.get("prompt_tokens")
            )
            u_out = (
                cli_usage.get("output_tokens")
                if cli_usage.get("output_tokens") is not None
                else cli_usage.get("completion_tokens")
            )
            u_tot = cli_usage.get("total_tokens")
            in_ok = isinstance(u_in, int) and not isinstance(u_in, bool) and u_in >= 0
            out_ok = isinstance(u_out, int) and not isinstance(u_out, bool) and u_out >= 0
            tot_ok = isinstance(u_tot, int) and not isinstance(u_tot, bool) and u_tot >= 0
            if not in_ok and out_ok and tot_ok and u_tot >= u_out:
                u_in = u_tot - u_out
                in_ok = True
            if not out_ok and in_ok and tot_ok and u_tot >= u_in:
                u_out = u_tot - u_in
                out_ok = True

            # Cached token accounting:
            # 1) Inclusive fields (OpenAI/Codex cached_input_tokens, prompt_tokens_details.cached_tokens,
            #    DeepSeek prompt_cache_hit_tokens): already counted inside u_in.
            # 2) Additive fields (Anthropic cache_read_input_tokens): separate from u_in.
            pt_details = cli_usage.get("prompt_tokens_details")
            raw_incl_cached = (
                cli_usage.get("cached_input_tokens")
                if cli_usage.get("cached_input_tokens") is not None
                else (
                    pt_details.get("cached_tokens")
                    if isinstance(pt_details, dict) and pt_details.get("cached_tokens") is not None
                    else cli_usage.get("prompt_cache_hit_tokens")
                )
            )
            raw_add_cached = cli_usage.get("cache_read_input_tokens")
            incl_cached = (
                raw_incl_cached
                if (isinstance(raw_incl_cached, int) and not isinstance(raw_incl_cached, bool) and raw_incl_cached > 0)
                else 0
            )
            add_cached = (
                raw_add_cached
                if (isinstance(raw_add_cached, int) and not isinstance(raw_add_cached, bool) and raw_add_cached > 0)
                else 0
            )

            if in_ok or out_ok:
                found_usage = True
                creation = cli_usage.get("cache_creation_input_tokens", 0)
                if type(creation) is not int or creation < 0:
                    creation = 0
                    obj_ambiguous = True
                if incl_cached > (u_in if in_ok else 0):
                    incl_cached = 0
                    obj_ambiguous = True
                eff_in = (u_in if in_ok else 0) + add_cached + creation
                eff_cached = min(eff_in, incl_cached + add_cached)
                if in_ok:
                    sum_in += eff_in
                    sum_cached += eff_cached
                else:
                    obj_ambiguous = True
                if out_ok:
                    sum_out += u_out
                else:
                    obj_ambiguous = True
                obj_usage_cost = estimate_cost_usd(
                    profile,
                    eff_in if in_ok else 0,
                    u_out if out_ok else 0,
                    cached_input_tokens=eff_cached if in_ok else 0,
                )
                if in_ok and out_ok and tot_ok and u_tot > (eff_in + u_out):
                    obj_ambiguous = True
                    extra_tok = u_tot - (eff_in + u_out)
                    min_rate = min(profile.input_usd_per_1m, profile.output_usd_per_1m)
                    extra_usd = (extra_tok / 1_000_000.0) * min_rate
                    min_extra_usd += extra_usd
                    obj_usage_cost += extra_usd
            elif tot_ok:
                found_usage = True
                obj_ambiguous = True
                min_rate = min(profile.input_usd_per_1m, profile.output_usd_per_1m)
                obj_usage_cost = (u_tot / 1_000_000.0) * min_rate
                min_extra_usd += obj_usage_cost
            else:
                obj_ambiguous = True
        raw_tc = obj.get("total_cost_usd")
        has_pos_tc = (
            isinstance(raw_tc, (int, float))
            and not isinstance(raw_tc, bool)
            and math.isfinite(raw_tc)
            and float(raw_tc) > 0
        )
        if has_pos_tc:
            explicit_cost = max(explicit_cost or 0.0, float(raw_tc))
            cost_after_last_tc = 0.0
            unresolved_ambiguity = False
        else:
            cost_after_last_tc += obj_usage_cost
            if obj_ambiguous:
                unresolved_ambiguity = True

    if found_usage or explicit_cost is not None:
        usage_cost = (
            (estimate_cost_usd(profile, sum_in, sum_out, cached_input_tokens=sum_cached) + min_extra_usd)
            if found_usage
            else 0.0
        )
        min_known = max(usage_cost, (explicit_cost or 0.0) + cost_after_last_tc)
        is_paid_all_zero = (
            profile_is_paid(profile)
            and explicit_cost is None
            and est_in > 0
            and sum_in == 0
            and sum_out == 0
            and min_extra_usd == 0.0
        )
        opaque = profile.reservation_usd is not None and not any((
            profile.input_usd_per_1m, profile.output_usd_per_1m, profile.cached_input_usd_per_1m
        )) and explicit_cost is None
        # A terminal parent bill does not establish whether it covers children.
        # Preserve the known lower bound for overrun handling in _dispatch_cli.
        exact_cost: float | None = None if (
            opaque or unresolved_ambiguity or truncated_jsonl or is_paid_all_zero or decoded.delegation_seen
        ) else min_known
        return (
            (sum_in if found_usage else est_in),
            (sum_out if found_usage else est_out),
            (sum_cached if found_usage else 0),
            exact_cost,
            min_known,
        )
    # JSON output was explicitly requested, yet no valid billing record was emitted (e.g. crash/truncated stdout):
    # return exact_cost=None so the store conservatively retains the reservation without fabricating measured overrun.
    return est_in, est_out, 0, (None if profile_is_paid(profile) else 0.0), 0.0


def _model_matches(profile: ModelProfile, actual: str) -> bool:
    expected = _model(profile).split("/")[-1].lower()
    observed = actual.split("/")[-1].lower()
    # Providers can report a dated release for a configured stable slug.
    return observed == expected or bool(re.fullmatch(re.escape(expected) + r"-(?:\d{8}|\d{4}-\d{2}-\d{2})", observed))


def _dispatch_cli(
    profile: ModelProfile,
    *,
    prompt: str,
    cwd: Path,
    timeout_sec: int,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    progress_callback: Callable[[], bool] | None = None,
    max_budget_usd: float | None = None,
) -> ExecutionResult:
    if not profile.cli_bin:
        raise RouterError(f"profile {profile.name!r} missing cli_bin")
    cmd = [profile.cli_bin, *profile.cli_args]
    protocol = _protocol(profile)
    if protocol in _HELP_REQUIRED and protocol != "dsh" and not _model_args(profile.cli_args):
        offset = 2 if protocol in ("codex", "opencode") else 1
        cmd[offset:offset] = ["--model", profile.model]
    if protocol == "opencode" and not _cli_requests_json_output(profile.cli_args):
        cmd[2:2] = ["--format", "json"]
        profile = replace(profile, cli_args=tuple(cmd[1:]))
    effective_max_budget: float | None = None
    if max_budget_usd is not None:
        raw_cap = float(max_budget_usd)
        effective_max_budget = raw_cap if math.isfinite(raw_cap) else 0.0
    if Path(profile.cli_bin).name == "claude":
        # Scan ALL --max-budget-usd flags BEFORE option terminator (--) so stricter caps are honored & clamped
        opt_end = cmd.index("--") if "--" in cmd else len(cmd)
        flag_indices: list[tuple[int, bool]] = []
        for i in range(opt_end):
            arg = cmd[i]
            if arg == "--max-budget-usd" and i + 1 < opt_end:
                flag_indices.append((i, False))
                try:
                    existing = float(cmd[i + 1])
                    if math.isfinite(existing) and existing >= 0:
                        effective_max_budget = (
                            min(effective_max_budget, existing)
                            if effective_max_budget is not None
                            else existing
                        )
                except ValueError:
                    pass
            elif arg.startswith("--max-budget-usd="):
                flag_indices.append((i, True))
                try:
                    existing = float(arg.split("=", 1)[1])
                    if math.isfinite(existing) and existing >= 0:
                        effective_max_budget = (
                            min(effective_max_budget, existing)
                            if effective_max_budget is not None
                            else existing
                        )
                except ValueError:
                    pass
        if effective_max_budget is not None and effective_max_budget >= 0:
            # Round DOWN (floor) to 6 decimal places so the CLI flag never exceeds the reserved cap
            floored = math.floor(effective_max_budget * 1_000_000.0) / 1_000_000.0
            effective_max_budget = floored
            cap_str = f"{floored:.6f}"
            for idx, is_eq in flag_indices:
                if is_eq:
                    cmd[idx] = f"--max-budget-usd={cap_str}"
                else:
                    cmd[idx + 1] = cap_str
            if not flag_indices and floored > 0:
                cmd[opt_end:opt_end] = ["--max-budget-usd", cap_str]

    if effective_max_budget is not None and profile_is_paid(profile):
        est_in_cost = (len(prompt.encode("utf-8", errors="replace")) / 1_000_000.0) * _max_input_usd_per_1m(profile)
        if effective_max_budget <= 0 or est_in_cost > effective_max_budget:
            cli_err = (
                f"prompt exceeds single-turn cli budget ceiling ({est_in_cost:.6f} > {effective_max_budget:.6f} USD)"
                if effective_max_budget > 0
                else f"cli dispatch budget cap reached ({est_in_cost:.6f} / {effective_max_budget:.6f} USD)"
            )
            return ExecutionResult(
                ok=False,
                output="",
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                actual_usd=0.0,
                error=cli_err,
                dispatched=False,
            )
    use_stdin = _transport(profile) == "stdin"
    if not use_stdin:
        cmd.append(prompt)
    try:
        kwargs = dict(cwd=str(cwd), env=_scrubbed_worker_env(profile),
                      input=prompt if use_stdin else None, timeout=timeout_sec)
        if runner is subprocess.run:
            proc = cli_events.monitored_run(cmd, progress=progress_callback, **kwargs)
        else:
            proc = runner(cmd, capture_output=True, text=True, check=False, **kwargs)
    except cli_events.LostLease:
        return ExecutionResult(False, "", 125, profile.name, profile.model,
                               error="progress_lease_lost", uncertain=True)
    except OSError:
        return ExecutionResult(
            ok=False,
            output="",
            exit_code=127,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error=f"CLI binary not found: {profile.cli_bin}",
            dispatched=False,
        )
    except subprocess.TimeoutExpired as exc:
        partial_out = (
            exc.stdout
            if isinstance(exc.stdout, str)
            else (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else "")
        )
        est_in = max(1, len(prompt.encode("utf-8")) // 4)
        est_out = max(0, len(partial_out.encode("utf-8")) // 4)
        partial = cli_events.decode(protocol, partial_out) if _cli_requests_json_output(profile.cli_args) else cli_events.Reply()
        est_in, est_out, cached_on_to, _exact_on_to, reported_cost = _extract_cli_billing(
            profile, partial_out, est_in, est_out, partial
        )
        over_eff = effective_max_budget is not None and reported_cost > effective_max_budget + 1e-9
        # A timed-out subprocess may have emitted incomplete billing; retain full reservation (None)
        # unless reported_cost strictly exceeds the full reservation cap.
        actual_on_timeout: float | None = (
            reported_cost
            if (over_eff and max_budget_usd is not None and reported_cost > float(max_budget_usd) + 1e-9)
            else None
        )
        err_msg = (
            f"cli dispatch exceeded max_budget_usd ({reported_cost:.6f} > {effective_max_budget:.6f})"
            if over_eff
            else f"CLI execution timed out after {timeout_sec}s"
        )
        return ExecutionResult(
            ok=False,
            output=partial_out,
            exit_code=124,
            provider=profile.name,
            model=profile.model,
            input_tokens=est_in,
            output_tokens=est_out,
            cached_input_tokens=cached_on_to,
            actual_usd=actual_on_timeout,
            error=err_msg,
            uncertain=True,
            identity_drift=any(not _model_matches(profile, actual) for actual in partial.models),
        )

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").lower()
    safe_failure = next((reason for reason, terms in (
        ("auth_required", ("401", "login", "sign in", "auth", "api key", "credential")),
        ("permission_denied", ("403", "permission")),
        ("quota_or_rate_limit", ("429", "quota", "credit", "rate limit")),
        ("model_unavailable", ("unknown model", "unsupported model", "model not found")),
    ) if any(term in err for term in terms)), "")
    est_in = max(1, len(prompt.encode("utf-8")) // 4)
    est_out = max(0, len(out.encode("utf-8")) // 4)
    structured = _cli_requests_json_output(profile.cli_args)
    decoded = cli_events.decode(protocol, out) if structured else cli_events.Reply(output=out)
    est_in, est_out, cached_in, exact_cost, min_known_cost = _extract_cli_billing(profile, out, est_in, est_out, decoded)
    drift = any(not _model_matches(profile, actual) for actual in decoded.models)
    if structured and not (decoded.output or decoded.billing or decoded.failure):
        decoded.failure = "missing_cli_result"

    # On non-zero CLI exit with JSON/JSONL output, a partial stream may have stopped before final billing
    if proc.returncode != 0 and _cli_requests_json_output(profile.cli_args) and profile_is_paid(profile):
        exact_cost = None
    budget_err = ""
    if effective_max_budget is not None and min_known_cost > effective_max_budget + 1e-9:
        budget_err = f"cli dispatch exceeded max_budget_usd ({min_known_cost:.6f} > {effective_max_budget:.6f})"
    # When exact_cost is None (ambiguous/incomplete billing), only substitute min_known_cost if it exceeds
    # the caller's full reservation cap (max_budget_usd); otherwise keep None so the store retains reserved_usd!
    actual_out_cost: float | None = (
        min_known_cost
        if (
            budget_err
            and (
                exact_cost is not None
                or (max_budget_usd is not None and min_known_cost > float(max_budget_usd) + 1e-9)
            )
        )
        else exact_cost
    )
    ok = proc.returncode == 0 and not budget_err and not decoded.failure and not drift
    return ExecutionResult(
        ok=ok,
        output=decoded.output,
        usage_source=(protocol + ":usage") if exact_cost is not None else "reserved",
        session_id=decoded.session,
        identity_drift=drift,
        exit_code=proc.returncode if ok else (proc.returncode or 1),
        provider=profile.name,
        model=profile.model,
        input_tokens=est_in,
        output_tokens=est_out,
        cached_input_tokens=cached_in,
        actual_usd=actual_out_cost,
        error="" if ok else (budget_err or safe_failure or decoded.failure or f"exit_code={proc.returncode}"),
    )


def _run_git_with_deadline(args: list[str], cwd: Path, deadline: float | None) -> tuple[int, str, str]:
    if deadline is not None:
        rem: float | None = deadline - time.monotonic()
        if rem <= 0:
            return 124, "", "structured edit deadline exceeded"
    else:
        rem = None
    proc = subprocess.Popen(
        ["git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args[1:]],
        cwd=str(cwd),
        env={k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL") if k in os.environ},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=rem)
        return proc.returncode or 0, stdout or "", stderr or ""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        return 124, "", "structured edit deadline exceeded"


def _apply_structured_edits_if_present(
    content: str,
    cwd: Path,
    *,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
) -> str | None:
    """If an HTTP model returned a JSON edit bundle, apply files strictly within ``cwd`` and commit.

    Expected JSON format:
    ``{"edits": [{"path": "rel/file.py", "content": "..."}], "commit_message": "..."}``
    Returns error message on invalid/unsafe bundle, or ``None`` if applied/no bundle.
    """
    text = content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            text = "\n".join(lines[1:-1]).strip()
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("edits"), list) or not obj["edits"]:
        return None

    root = cwd.resolve()
    written: list[str] = []
    for item in obj["edits"]:
        if not isinstance(item, dict):
            return "invalid_edit_entry"
        rel = str(item.get("path") or "").strip()
        file_content = item.get("content")
        if not rel or not isinstance(file_content, str):
            return "invalid_edit_path_or_content"
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return f"edit_path_escape:{rel}"
        if (cancel_event is not None and cancel_event.is_set()) or (deadline is not None and time.monotonic() >= deadline):
            return "structured edit deadline exceeded"
        if any(p.casefold() == ".git" for p in target.relative_to(root).parts):
            return "cannot modify .git metadata"
        target.parent.mkdir(parents=True, exist_ok=True)
        if (cancel_event is not None and cancel_event.is_set()) or (deadline is not None and time.monotonic() >= deadline):
            return "structured edit deadline exceeded"
        target.write_text(file_content, encoding="utf-8")
        written.append(target.relative_to(root).as_posix())

    if (root / ".git").exists():
        if (cancel_event is not None and cancel_event.is_set()) or (deadline is not None and time.monotonic() >= deadline):
            return "structured edit deadline exceeded"
        rc_add, _out_add, err_add = _run_git_with_deadline(
            ["git", "-C", str(root), "add", "--", *written], root, deadline
        )
        if rc_add != 0:
            return f"git_add_failed:{err_add.strip()}"
        if (cancel_event is not None and cancel_event.is_set()) or (deadline is not None and time.monotonic() >= deadline):
            return "structured edit deadline exceeded"
        msg = str(obj.get("commit_message") or "spine-v3: apply model edits").strip()
        rc_cm, out_cm, err_cm = _run_git_with_deadline(
            ["git", "-c", "commit.gpgsign=false", "-C", str(root), "commit", "-m", msg], root, deadline
        )
        if rc_cm != 0:
            return f"git_commit_failed:{err_cm.strip() or out_cm.strip()}"
    return None


_NATIVE_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List relative file paths in the isolated workspace.",
            "parameters": {
                "type": "object",
                "properties": {"subdir": {"type": "string", "default": "."}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write or overwrite a file inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact substring in a workspace file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command inside the isolated workspace (tests, grep, git commit).",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    },
]


def _resolve_in_cwd(cwd: Path, rel: str) -> Path:
    root = cwd.resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise RouterError(f"path escapes workspace: {rel}") from exc
    if any(p.casefold() == ".git" for p in target.relative_to(root).parts):
        raise RouterError("cannot modify .git metadata or read it directly")
    return target


def _execute_native_tool(
    name: str,
    arguments: dict[str, Any],
    cwd: Path,
    profile: ModelProfile,
    *,
    cmd_timeout_sec: int = 120,
    cancel_event: threading.Event | None = None,
) -> str:
    """Execute one sandboxed workspace tool call for an OpenAI-compatible HTTP model."""
    try:
        if cancel_event is not None and cancel_event.is_set():
            return json.dumps({"ok": False, "error": "tool execution cancelled after timeout"})
        root = cwd.resolve()
        if name == "list_files":
            base = _resolve_in_cwd(cwd, str(arguments.get("subdir") or "."))
            files = [
                p.relative_to(root).as_posix()
                for p in sorted(base.rglob("*"))
                if p.is_file() and ".git" not in p.parts
            ][:200]
            return json.dumps({"files": files}, ensure_ascii=False)
        if name == "read_file":
            p = _resolve_in_cwd(cwd, str(arguments["path"]))
            text = p.read_text(encoding="utf-8", errors="replace")
            return text[:20_000]
        if name == "write_file":
            p = _resolve_in_cwd(cwd, str(arguments["path"]))
            if cancel_event is not None and cancel_event.is_set():
                return json.dumps({"ok": False, "error": "tool execution cancelled after timeout"})
            p.parent.mkdir(parents=True, exist_ok=True)
            if cancel_event is not None and cancel_event.is_set():
                return json.dumps({"ok": False, "error": "tool execution cancelled after timeout"})
            p.write_text(str(arguments["content"]), encoding="utf-8")
            return json.dumps({"ok": True, "path": str(arguments["path"])})
        if name == "edit_file":
            p = _resolve_in_cwd(cwd, str(arguments["path"]))
            orig = p.read_text(encoding="utf-8")
            old = str(arguments["old_text"])
            if old not in orig:
                return json.dumps({"ok": False, "error": "old_text not found"})
            if cancel_event is not None and cancel_event.is_set():
                return json.dumps({"ok": False, "error": "tool execution cancelled after timeout"})
            p.write_text(orig.replace(old, str(arguments["new_text"]), 1), encoding="utf-8")
            return json.dumps({"ok": True, "path": str(arguments["path"])})
        if name == "run_command":
            deadline = time.monotonic() + cmd_timeout_sec
            for invocation in worker_commands.commands(str(arguments["command"]), cwd):
                if cancel_event is not None and cancel_event.is_set():
                    return json.dumps({"ok": False, "error": "command cancelled"})
                try:
                    proc = cli_events.monitored_run(
                        invocation, timeout=max(0, deadline - time.monotonic()), input=None,
                        progress=None, cwd=str(cwd), env={k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL")
                                                        if k in os.environ},
                    )
                except subprocess.TimeoutExpired:
                    return json.dumps({"ok": False, "error": "command timed out"})
                if proc.returncode:
                    break
            return json.dumps({"exit_code": proc.returncode, "stdout": (proc.stdout or "")[-4000:],
                               "stderr": (proc.stderr or "")[-2000:]}, ensure_ascii=False)
        return json.dumps({"ok": False, "error": f"unknown tool: {name}"})
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)})


def _dispatch_openai_compat(
    profile: ModelProfile,
    *,
    prompt: str,
    cwd: Path,
    timeout_sec: int,
    http_opener: Callable[..., Any],
    system_prompt: str = "",
    max_input_tokens: int = 80_000,
    max_tool_turns: int = 12,
    enable_tools: bool = True,
    max_budget_usd: float | None = None,
) -> ExecutionResult:
    if not _is_valid_http_url(profile.base_url or ""):
        return ExecutionResult(
            ok=False,
            output="",
            exit_code=4,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error=f"profile {profile.name!r} has invalid base_url: {profile.base_url!r}",
            dispatched=False,
        )
    api_key = os.environ.get(profile.api_key_env, "") if profile.api_key_env else "local"
    if profile.api_key_env and not api_key:
        return ExecutionResult(
            ok=False,
            output="",
            exit_code=4,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error=f"missing required API key env var: {profile.api_key_env}",
            dispatched=False,
        )
    # Conservative upper bound (1 UTF-8 byte <= 1 token) guarantees prompt cannot exceed 80k tokens
    prompt_bytes = len(system_prompt.encode("utf-8", errors="replace")) + len(
        prompt.encode("utf-8", errors="replace")
    )
    if prompt_bytes > max_input_tokens:
        return ExecutionResult(
            ok=False,
            output="",
            exit_code=2,
            provider=profile.name,
            model=profile.model,
            actual_usd=0.0,
            error=f"prompt exceeds conservative max_input_tokens bound ({prompt_bytes} bytes > {max_input_tokens})",
            dispatched=False,
        )

    url = profile.base_url.rstrip("/") + "/chat/completions"
    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    total_in_tok = 0
    total_out_tok = 0
    total_cached_in_tok = 0
    conserv_in_tok = 0
    conserv_out_tok = 0
    extra_known_usd = 0.0
    last_turn_in_tok = 0
    prev_msg_bytes = 0
    all_usage_known = True
    tools_bytes = len(json.dumps(_NATIVE_TOOL_SCHEMAS, ensure_ascii=False).encode("utf-8")) if enable_tools else 0
    final_content = ""
    deadline = time.monotonic() + float(timeout_sec)
    if max_budget_usd is not None:
        raw_cap = float(max_budget_usd)
        budget_cap = raw_cap if math.isfinite(raw_cap) else 0.0
    else:
        budget_cap = estimate_max_reservation_usd(profile, max_input_tokens=max_input_tokens, max_output_tokens=16_000)

    def _known_cost() -> float:
        return estimate_cost_usd(profile, total_in_tok, total_out_tok, cached_input_tokens=total_cached_in_tok) + extra_known_usd

    def _record_usage_dict(usage: dict[str, Any], est_in_fallback: int, out_fallback: int) -> None:
        nonlocal total_in_tok, total_out_tok, total_cached_in_tok, conserv_in_tok, conserv_out_tok
        nonlocal extra_known_usd, last_turn_in_tok, all_usage_known
        # Track KV-Cache hits (OpenAI prompt_tokens_details.cached_tokens or DeepSeek prompt_cache_hit_tokens)
        details = usage.get("prompt_tokens_details")
        raw_cached = (
            details.get("cached_tokens")
            if isinstance(details, dict) and details.get("cached_tokens") is not None
            else usage.get("prompt_cache_hit_tokens")
        )
        raw_pt = usage.get("prompt_tokens")
        raw_ct = usage.get("completion_tokens")
        raw_tt = usage.get("total_tokens")
        pt_ok = isinstance(raw_pt, int) and not isinstance(raw_pt, bool) and raw_pt >= 0
        ct_ok = isinstance(raw_ct, int) and not isinstance(raw_ct, bool) and raw_ct >= 0
        tt_ok = isinstance(raw_tt, int) and not isinstance(raw_tt, bool) and raw_tt >= 0
        if not pt_ok and ct_ok and tt_ok and raw_tt >= raw_ct:
            raw_pt = raw_tt - raw_ct
            pt_ok = True
        if not ct_ok and pt_ok and tt_ok and raw_tt >= raw_pt:
            raw_ct = raw_tt - raw_pt
            ct_ok = True
        # Reject impossible all-zero usage on non-empty paid turns (after inference; only when total_tokens is absent or 0)
        if (
            est_in_fallback > 0
            and profile_is_paid(profile)
            and ((pt_ok and ct_ok and raw_pt == 0 and raw_ct == 0 and (not tt_ok or raw_tt == 0)) or (not pt_ok and not ct_ok and tt_ok and raw_tt == 0))
        ):
            all_usage_known = False
            last_turn_in_tok = est_in_fallback
            conserv_in_tok += est_in_fallback
            conserv_out_tok += out_fallback
            return
        if pt_ok:
            if type(raw_cached) is int and 0 <= raw_cached <= raw_pt:
                total_cached_in_tok += raw_cached
            elif raw_cached is not None:
                all_usage_known = False
            if raw_pt == 0 and not ct_ok and est_in_fallback > 0 and profile_is_paid(profile):
                all_usage_known = False
                last_turn_in_tok = est_in_fallback
                conserv_in_tok += est_in_fallback
            else:
                last_turn_in_tok = raw_pt
                total_in_tok += raw_pt
                conserv_in_tok += raw_pt
        elif not ct_ok and tt_ok:
            all_usage_known = False
            last_turn_in_tok = raw_tt
            max_rate = max(_max_input_usd_per_1m(profile), profile.output_usd_per_1m)
            extra_known_usd += (raw_tt / 1_000_000.0) * max_rate
            if profile.output_usd_per_1m >= _max_input_usd_per_1m(profile):
                conserv_out_tok += raw_tt
            else:
                conserv_in_tok += raw_tt
        else:
            all_usage_known = False
            last_turn_in_tok = est_in_fallback
            conserv_in_tok += est_in_fallback
        if ct_ok:
            if raw_ct == 0 and not pt_ok and profile_is_paid(profile):
                all_usage_known = False
                conserv_out_tok += out_fallback
            else:
                total_out_tok += raw_ct
                conserv_out_tok += raw_ct
        elif not (not pt_ok and tt_ok):
            all_usage_known = False
            conserv_out_tok += out_fallback
        if pt_ok and ct_ok and tt_ok and raw_tt > (raw_pt + raw_ct):
            all_usage_known = False
            extra_tok = raw_tt - (raw_pt + raw_ct)
            max_rate = max(_max_input_usd_per_1m(profile), profile.output_usd_per_1m)
            extra_known_usd += (extra_tok / 1_000_000.0) * max_rate
            if profile.output_usd_per_1m >= _max_input_usd_per_1m(profile):
                conserv_out_tok += extra_tok
            else:
                conserv_in_tok += extra_tok

    def _accrued_cost() -> float | None:
        known = _known_cost()
        if profile_is_paid(profile) and budget_cap >= 0 and known > budget_cap + 1e-9:
            return known
        if not all_usage_known:
            return None
        return known

    for turn_idx in range(max(1, max_tool_turns)):
        remaining_sec = deadline - time.monotonic()
        if remaining_sec <= 1.0:
            return ExecutionResult(
                ok=False,
                output=final_content,
                exit_code=124,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                cached_input_tokens=total_cached_in_tok,
                actual_usd=0.0 if turn_idx == 0 else _accrued_cost(),
                error=f"dispatch timeout exceeded ({timeout_sec}s)",
                dispatched=turn_idx > 0,
            )

        # Enforce hard per-attempt budget ceiling on EVERY turn (including turn 0)
        turn_max_tokens = 16_000
        msg_bytes = len(json.dumps(messages, ensure_ascii=False).encode("utf-8", errors="replace")) + tools_bytes
        delta_msg_bytes = max(0, msg_bytes - prev_msg_bytes) if turn_idx > 0 else 0
        est_next_in_tok = max(msg_bytes, last_turn_in_tok + delta_msg_bytes)
        prev_msg_bytes = msg_bytes
        if profile_is_paid(profile):
            accrued = max(estimate_cost_usd(profile, conserv_in_tok, conserv_out_tok), _known_cost())
            est_in_cost = (est_next_in_tok / 1_000_000.0) * _max_input_usd_per_1m(profile)
            remaining_usd = budget_cap - accrued - est_in_cost
            if budget_cap <= 0 or remaining_usd <= 0:
                if turn_idx == 0 and budget_cap > 0:
                    stop_msg = f"prompt exceeds single-turn budget ceiling ({est_in_cost:.6f} > {budget_cap:.6f} USD)"
                elif turn_idx == 0 or accrued > budget_cap + 1e-9:
                    stop_msg = f"tool loop budget cap reached ({accrued:.6f} / {budget_cap:.6f} USD)"
                else:
                    stop_msg = f"stopped before next turn to stay within budget ({accrued:.6f} / {budget_cap:.6f} USD)"
                return ExecutionResult(
                    ok=False,
                    output=final_content,
                    exit_code=1,
                    provider=profile.name,
                    model=profile.model,
                    input_tokens=total_in_tok,
                    output_tokens=total_out_tok,
                    actual_usd=0.0 if turn_idx == 0 else _accrued_cost(),
                    error=stop_msg,
                    dispatched=turn_idx > 0,
                )
            if profile.output_usd_per_1m > 0:
                affordable_out = int((remaining_usd / profile.output_usd_per_1m) * 1_000_000)
                if affordable_out < 128:
                    if turn_idx == 0 and budget_cap > 0:
                        stop_msg = f"prompt leaves insufficient output headroom ({remaining_usd:.6f} / {budget_cap:.6f} USD)"
                    elif turn_idx == 0 or accrued > budget_cap + 1e-9:
                        stop_msg = f"tool loop budget cap reached ({accrued:.6f} / {budget_cap:.6f} USD)"
                    else:
                        stop_msg = f"stopped before next turn to stay within budget ({accrued:.6f} / {budget_cap:.6f} USD)"
                    return ExecutionResult(
                        ok=False,
                        output=final_content,
                        exit_code=1,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=0.0 if turn_idx == 0 else _accrued_cost(),
                        error=stop_msg,
                        dispatched=turn_idx > 0,
                    )
                turn_max_tokens = min(16_000, affordable_out)

        payload: dict[str, Any] = {
            "model": profile.model,
            "messages": messages,
            profile.max_tokens_param: turn_max_tokens,
        }
        if profile.temperature is not None:
            payload["temperature"] = profile.temperature
        if enable_tools:
            payload["tools"] = _NATIVE_TOOL_SCHEMAS

        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=True).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        fetch_box: dict[str, Any] = {"chunks": []}
        fetch_done = threading.Event()

        def _read_resp_into_chunks(resp: Any) -> bytes:
            chunks: list[bytes] = fetch_box["chunks"]
            total_bytes = sum(len(c) for c in chunks)
            inner_resp = getattr(resp, "fp", None) if isinstance(resp, urllib.error.HTTPError) else resp
            sock_holder = inner_resp if inner_resp is not None else resp
            raw_sock = getattr(getattr(getattr(sock_holder, "fp", None), "raw", None), "_sock", None)
            if raw_sock is None:
                raw_sock = getattr(getattr(sock_holder, "raw", None), "_sock", None)
            if isinstance(resp, urllib.error.HTTPError):
                fp = getattr(resp, "fp", None)
                raw_read1 = getattr(fp, "read1", None) if (fp is not None and "read" not in type(resp).__dict__) else None
            else:
                raw_read1 = getattr(resp, "read1", None)
            read_fn = raw_read1 or resp.read
            timer: threading.Timer | None = None
            if raw_sock is not None and hasattr(raw_sock, "shutdown"):
                def _abort_sock(s: Any = raw_sock) -> None:
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

                timer = threading.Timer(max(0.1, deadline - time.monotonic()), _abort_sock)
                timer.daemon = True
                timer.start()
            try:
                try:
                    while True:
                        rem_read = deadline - time.monotonic()
                        if rem_read <= 0:
                            raise TimeoutError(f"response body deadline exceeded ({timeout_sec}s)")
                        if raw_sock is not None and hasattr(raw_sock, "settimeout"):
                            try:
                                raw_sock.settimeout(max(0.25, rem_read))
                            except OSError:
                                pass
                        chunk = read_fn(4096)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        total_bytes += len(chunk)
                        if total_bytes > 2_000_000:
                            raise OSError("response body exceeded 2MB safety cap")
                except (TypeError, AttributeError):
                    try:
                        data = resp.read()
                    except http.client.IncompleteRead as ir:
                        if ir.partial and total_bytes < 2_000_000:
                            chunks.append(ir.partial[: max(0, 2_000_000 - total_bytes)])
                        raise
                    if isinstance(data, (bytes, bytearray)) and data and total_bytes < 2_000_000:
                        chunks.append(bytes(data)[: max(0, 2_000_000 - total_bytes)])
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"response body deadline exceeded ({timeout_sec}s)")
                except http.client.IncompleteRead as ir:
                    if ir.partial and total_bytes < 2_000_000:
                        chunks.append(ir.partial[: max(0, 2_000_000 - total_bytes)])
                    raise
            finally:
                if timer is not None:
                    timer.cancel()
            if time.monotonic() >= deadline:
                raise TimeoutError(f"response body deadline exceeded ({timeout_sec}s)")
            return b"".join(chunks)

        def _fetch_body() -> Any:
            with http_opener(req, timeout=max(1.0, remaining_sec)) as resp:
                raw = _read_resp_into_chunks(resp)
                return json.loads(raw.decode("utf-8"))

        def _fetch_worker() -> None:
            try:
                fetch_box["body"] = _fetch_body()
            except urllib.error.HTTPError as exc:
                try:
                    fetch_box["err_raw"] = _read_resp_into_chunks(exc)
                except Exception:
                    pass
                fetch_box["exc"] = exc
            except Exception as exc:
                fetch_box["exc"] = exc
            finally:
                fetch_done.set()

        t_http = threading.Thread(target=_fetch_worker, daemon=True)
        t_http.start()
        try:
            if not fetch_done.wait(timeout=max(0.1, deadline - time.monotonic())):
                raise TimeoutError(f"http request deadline exceeded ({timeout_sec}s)")
            if "exc" in fetch_box:
                raise fetch_box["exc"]
            body = fetch_box["body"]
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            json.JSONDecodeError,
            UnicodeDecodeError,
            OSError,
            ValueError,
        ) as exc:
            err_raw = fetch_box.get("err_raw")
            if not err_raw:
                partial_chunks = list(fetch_box.get("chunks") or ())
                if partial_chunks:
                    err_raw = b"".join(partial_chunks)[:2_000_000]
            if isinstance(err_raw, (bytes, bytearray)) and err_raw:
                try:
                    err_body = json.loads(err_raw.decode("utf-8", errors="replace"))
                    if isinstance(err_body, dict) and isinstance(err_body.get("usage"), dict):
                        _record_usage_dict(err_body["usage"], est_next_in_tok, turn_max_tokens)
                except Exception:
                    pass
            return ExecutionResult(
                ok=False,
                output="",
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=_accrued_cost() if (
                    profile_is_paid(profile)
                    and budget_cap >= 0
                    and _known_cost() > budget_cap + 1e-9
                ) else None,
                error=f"http dispatch failed: {type(exc).__name__} {getattr(exc, 'code', '')}".strip(),
            )

        # Parse usage FIRST (even on malformed choices/message/non-dict JSON) so billable tokens are never discarded
        if isinstance(body, dict) and isinstance(body.get("usage"), dict):
            _record_usage_dict(body["usage"], est_next_in_tok, turn_max_tokens)
        else:
            all_usage_known = False
            last_turn_in_tok = est_next_in_tok
            conserv_in_tok += est_next_in_tok
            conserv_out_tok += turn_max_tokens

        if isinstance(body, dict) and isinstance(body.get("model"), str) and not _model_matches(profile, body["model"]):
            return ExecutionResult(False, "", 1, profile.name, body["model"], total_in_tok, total_out_tok,
                                   _accrued_cost(), identity_drift=True)
        # Enforce hard per-attempt budget cap IMMEDIATELY after usage update (before schema/tools!)
        known_cost_now = _known_cost()
        if (
            profile_is_paid(profile)
            and budget_cap >= 0
            and known_cost_now > budget_cap + 1e-9
        ):
            return ExecutionResult(
                ok=False,
                output=final_content,
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=known_cost_now,
                error=f"tool loop budget cap exceeded ({known_cost_now:.6f} > {budget_cap:.6f} USD)",
            )

        if not isinstance(body, dict) or not isinstance(body.get("choices"), list) or not body["choices"]:
            return ExecutionResult(
                ok=False,
                output="",
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=_accrued_cost(),
                error="invalid_response_schema: missing non-empty choices",
            )
        first = body["choices"][0]
        msg = first.get("message") if isinstance(first, dict) else None
        if not isinstance(msg, dict):
            return ExecutionResult(
                ok=False,
                output="",
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=_accrued_cost(),
                error="invalid_response_schema: missing message object",
            )

        tool_calls = msg.get("tool_calls")
        if tool_calls is not None and not isinstance(tool_calls, list):
            return ExecutionResult(False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                   _accrued_cost(), error="invalid_tool_call")
        if tool_calls and not enable_tools:
            return ExecutionResult(False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                   _accrued_cost(), error="tool_free_response_contains_calls")
        if enable_tools and isinstance(tool_calls, list) and tool_calls:
            messages.append(msg)
            ids = [call.get("id") for call in tool_calls if isinstance(call, dict)]
            if not all(isinstance(value, str) and value.strip() for value in ids) or len(ids) != len(set(ids)):
                return ExecutionResult(False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                       _accrued_cost(), error="invalid_tool_call_id")
            for tc in tool_calls:
                if not isinstance(tc, dict):
                    continue
                rem_tool_sec = deadline - time.monotonic()
                if rem_tool_sec <= 1.0:
                    return ExecutionResult(
                        ok=False,
                        output=final_content,
                        exit_code=124,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=_accrued_cost(),
                        error=f"dispatch timeout exceeded ({timeout_sec}s)",
                    )
                cmd_rem = int(min(120.0, rem_tool_sec))
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                fn_name = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except (ValueError, TypeError):
                    parsed_args = None
                if not isinstance(parsed_args, dict) or fn_name not in {s["function"]["name"] for s in _NATIVE_TOOL_SCHEMAS}:
                    return ExecutionResult(False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                           _accrued_cost(), error="unsupported_tool_call")
                if fn_name in ("read_file", "write_file", "edit_file", "list_files"):
                    key = "subdir" if fn_name == "list_files" else "path"
                    try:
                        _resolve_in_cwd(cwd, str(parsed_args.get(key, ".")))
                    except (RouterError, ValueError, OSError):
                        return ExecutionResult(False, "", 1, profile.name, profile.model, total_in_tok, total_out_tok,
                                               _accrued_cost(), error="tool_scope_rejected")
                tool_box: dict[str, Any] = {}
                tool_done = threading.Event()
                tool_cancel = threading.Event()

                def _run_tool(
                    _n: str = fn_name,
                    _a: dict[str, Any] = parsed_args,
                    _t: int = cmd_rem,
                    _c: threading.Event = tool_cancel,
                ) -> None:
                    try:
                        tool_box["out"] = _execute_native_tool(
                            _n, _a, cwd, profile, cmd_timeout_sec=_t, cancel_event=_c
                        )
                    except Exception as exc:
                        tool_box["out"] = json.dumps({"ok": False, "error": str(exc)})
                    finally:
                        tool_done.set()

                t_tool = threading.Thread(target=_run_tool, daemon=True)
                t_tool.start()
                if not tool_done.wait(timeout=max(0.1, deadline - time.monotonic())):
                    tool_cancel.set()
                    return ExecutionResult(
                        ok=False,
                        output=final_content,
                        exit_code=124,
                        provider=profile.name,
                        model=profile.model,
                        input_tokens=total_in_tok,
                        output_tokens=total_out_tok,
                        actual_usd=_accrued_cost(),
                        error=f"dispatch timeout exceeded ({timeout_sec}s)",
                    )
                tool_out = str(tool_box.get("out") or "")
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(tc.get("id") or ""),
                        "content": tool_out,
                    }
                )
            continue

        if not isinstance(msg.get("content"), str):
            return ExecutionResult(
                ok=False,
                output="",
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=_accrued_cost(),
                error="invalid_response_schema: missing message.content",
            )
        final_content = msg["content"].encode("utf-8", errors="replace").decode("utf-8")
        if time.monotonic() >= deadline:
            return ExecutionResult(
                ok=False,
                output=final_content,
                exit_code=124,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=_accrued_cost(),
                error=f"dispatch timeout exceeded ({timeout_sec}s)",
            )
        break
    else:
        known_cost = _known_cost()
        cost_final = _accrued_cost()
        if (
            profile_is_paid(profile)
            and budget_cap >= 0
            and known_cost > budget_cap + 1e-9
        ):
            return ExecutionResult(
                ok=False,
                output=final_content,
                exit_code=1,
                provider=profile.name,
                model=profile.model,
                input_tokens=total_in_tok,
                output_tokens=total_out_tok,
                actual_usd=max(known_cost, cost_final) if cost_final is not None else known_cost,
                error=f"tool loop budget cap exceeded ({known_cost:.6f} > {budget_cap:.6f} USD)",
            )
        return ExecutionResult(
            ok=False,
            output=final_content,
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            actual_usd=cost_final,
            error=f"exceeded max_tool_turns={max_tool_turns}",
        )

    cost: float | None = _accrued_cost()
    known_cost = _known_cost()
    if (
        profile_is_paid(profile)
        and budget_cap >= 0
        and known_cost > budget_cap + 1e-9
    ):
        return ExecutionResult(
            ok=False,
            output=final_content,
            exit_code=1,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            actual_usd=max(known_cost, cost) if cost is not None else known_cost,
            error=f"tool loop budget cap reached ({known_cost:.6f} > {budget_cap:.6f} USD)",
        )

    if not enable_tools:
        return ExecutionResult(
            ok=True,
            output=final_content,
            exit_code=0,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            actual_usd=cost,
            cached_input_tokens=total_cached_in_tok,
        )

    edit_box: dict[str, Any] = {}
    edit_done = threading.Event()
    edit_cancel = threading.Event()

    def _run_edits() -> None:
        try:
            edit_box["err"] = _apply_structured_edits_if_present(
                final_content, cwd, deadline=deadline, cancel_event=edit_cancel
            )
        except Exception as exc:
            edit_box["err"] = str(exc)
        finally:
            edit_done.set()

    t_edit = threading.Thread(target=_run_edits, daemon=True)
    t_edit.start()
    if not edit_done.wait(timeout=max(0.1, deadline - time.monotonic())):
        edit_cancel.set()
        return ExecutionResult(
            ok=False,
            output=final_content,
            exit_code=124,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            actual_usd=cost,
            error=f"dispatch timeout exceeded ({timeout_sec}s)",
        )
    apply_err = edit_box.get("err")
    if apply_err is not None:
        return ExecutionResult(
            ok=False,
            output=final_content,
            exit_code=124 if "deadline exceeded" in str(apply_err) else 1,
            provider=profile.name,
            model=profile.model,
            input_tokens=total_in_tok,
            output_tokens=total_out_tok,
            actual_usd=cost,
            error=str(apply_err),
        )

    return ExecutionResult(
        ok=True,
        output=final_content,
        exit_code=0,
        provider=profile.name,
        model=profile.model,
        input_tokens=total_in_tok,
        output_tokens=total_out_tok,
        cached_input_tokens=total_cached_in_tok,
        actual_usd=cost,
    )
