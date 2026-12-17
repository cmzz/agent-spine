"""Compare two commits with an independent suite. Never change a delivery verdict."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import contracts, digest, oracle, policy, remember

_ENTRY = "python -I -B judge.py"


def _plan(
    store,
    gid: str,
    candidate: str,
    suite: Path,
    change: str,
    include_paths: list[str],
    repeat: int = 1,
):
    if type(repeat) is not int or not 1 <= repeat <= 5:
        raise ValueError("challenge_repeat_must_be_1_to_5")
    if not contracts._NAME.fullmatch(change) or change == "archive":
        raise ValueError("challenge_invalid_change")
    goal = store.get_goal(gid)
    version = next(
        v for v in digest.series_report(store, gid)["versions"] if v["goal_id"] == gid
    )
    base = version["delivery_sha"]
    original = goal["contract"]
    if not base or original["contract_digest"] != version["digest"]:
        raise ValueError("challenge_requires_verified_delivery")
    repo = Path(goal["repo_root"]).resolve()
    if suite.is_relative_to(repo) or repo.is_relative_to(suite):
        raise ValueError("challenge_requires_external_suite")
    target = contracts.resolve_base(repo, candidate)
    contracts.require_descendant(repo, base, target)
    ok, changed = oracle._git_changed_files(repo, base, target)
    if not ok:
        raise ValueError("challenge_diff_unreadable")
    paths = sorted(changed)
    # Diagnostic reads may include subsequent edits. No write authority is granted.
    extra = []
    for name in paths:
        if contracts._reserved(original, contracts._relative(name)):
            raise ValueError(f"challenge_protected_path:{name}")
        if not any(
            contracts._inside(name, scope) for scope in original["write_scopes"]
        ):
            extra.append(name)
    if set(extra) != set(include_paths):
        raise ValueError("challenge_requires_exact_include_paths:" + ",".join(extra))
    hashes = oracle.snapshot_holdout_hashes(suite)
    if "judge.py" not in hashes:
        raise ValueError("challenge_missing_judge")
    sources, cases = contracts._read_spec(suite, change)
    criteria = {
        "oracle_cmd": _ENTRY,
        "oracle_version": "challenge-v1",
        "holdout_enabled": True,
        "holdout_hashes": hashes,
        "protected_paths": original["protected_paths"],
        "protected_hashes": original["protected_hashes"],
        "target_metric": None,
        "metric_direction": "higher",
    }
    contract = {
        **criteria,
        "oracle_digest": contracts.digest(criteria),
        "goal_id": gid,
        "revision": goal["revision"],
        "original_digest": version["digest"],
        "base_sha": base,
        "candidate_sha": target,
        "change": change,
        "write_scopes": paths,
        "sources": sources,
        "scenarios": cases,
        "scenario_ids": sorted(c["id"] for c in cases),
        "exclusions": contracts._exclusions(sources, change, None),
    }
    # Single-round approvals predate --repeat. Retain their exact digest.
    if repeat > 1:
        contract["repeat"] = repeat
    contract["contract_digest"] = contracts.digest(contract)
    contracts.check_paths(contract, paths)
    preview = {
        k: contract[k]
        for k in (
            "goal_id",
            "original_digest",
            "change",
            "base_sha",
            "candidate_sha",
            "scenario_ids",
            "oracle_digest",
            "oracle_cmd",
            "exclusions",
        )
    }
    preview.update(
        changed_paths=paths,
        outside_original_scope=extra,
        suite_digest=contracts.digest(hashes),
        repeat=repeat,
        advisory=True,
    )
    return repo, contract, preview


def _run_suite(command, *, shell, env, **kwargs):
    # Run only the fixed external entry point, never the repository's own judge.
    entry = Path(env["SPINE_HOLDOUT_DIR"]) / "judge.py"
    return subprocess.run([sys.executable, "-I", "-B", str(entry)], env=env, **kwargs)


def _measure(repo: Path, suite: Path, contract: dict, sha: str):
    with tempfile.TemporaryDirectory(prefix="spine-challenge-") as td:
        clean, checks = Path(td) / "repo", Path(td) / "suite"
        shutil.copytree(suite, checks, symlinks=True)
        contracts._git(
            repo,
            "clone",
            "--quiet",
            "--no-hardlinks",
            "--no-checkout",
            "--",
            str(repo),
            str(clean),
        )
        contracts._git(clean, "checkout", "--quiet", "--detach", sha)
        receipt = oracle.run_oracle(
            worktree=clean,
            oracle_cmd=_ENTRY,
            oracle_version=contract["oracle_version"],
            holdout_dir=checks,
            contract=contract,
            scope="final",
            candidate_commit=sha,
            runner=_run_suite,
        ).to_dict()
        if receipt["exit_code"] != 0:
            raise ValueError(
                f"challenge_incomparable:{sha}:{receipt['rejection_reason']}"
            )
        oracle.validate_receipt(contract, receipt, scope="final", candidate_commit=sha)
        return {
            "sha": sha,
            "result_digest": receipt["result_digest"],
            "checks": [
                {k: c[k] for k in ("id", "passed", "sha256")} for c in receipt["checks"]
            ],
        }


def _verdicts(rounds: list[dict], side: str) -> tuple[set[str], list[str]]:
    # Receipt validation already guarantees identical scenario coverage each time.
    # Evidence can vary even when every verdict is stable.
    passed = [{c["id"] for c in pair[side]["checks"] if c["passed"]} for pair in rounds]
    unstable = set.union(*passed) - set.intersection(*passed)
    return passed[0], sorted(unstable)


def compare(
    store, *, goal_id, candidate, suite, change, expect_digest, include_paths, repeat=1
):
    suite = Path(suite).resolve()
    repo, contract, preview = _plan(
        store, goal_id, candidate, suite, change, include_paths, repeat
    )
    key = contract["contract_digest"]
    if expect_digest is None:
        return {"ok": True, "preview": preview, "digest": key}
    if expect_digest != key:
        raise ValueError("challenge_preview_changed")
    rounds = [
        {
            "base": _measure(repo, suite, contract, contract["base_sha"]),
            "candidate": _measure(repo, suite, contract, contract["candidate_sha"]),
        }
        for _ in range(repeat)
    ]
    before, unstable_base = _verdicts(rounds, "base")
    after, unstable_candidate = _verdicts(rounds, "candidate")
    if unstable_base or unstable_candidate:
        return {
            "ok": False,
            "comparable": False,
            "error": "challenge_unstable",
            "goal_id": goal_id,
            "digest": key,
            "repeat": repeat,
            "rounds": rounds,
            "unstable": {"base": unstable_base, "candidate": unstable_candidate},
        }
    ids = set(contract["scenario_ids"])
    observation = {
        "digest": key,
        "change": change,
        "advisory": True,
        "comparable": True,
        "original_digest": contract["original_digest"],
        "suite_digest": preview["suite_digest"],
        "repeat": repeat,
        **rounds[0],
        "candidate_passed": after == ids,
        "fixed": sorted(after - before),
        "regressed": sorted(before - after),
        "still_failing": sorted(ids - before - after),
        "still_passing": sorted(before & after),
    }
    if repeat > 1:
        observation["rounds"] = rounds
    # Do not hold the writer lock across external checks. Revalidate on publication.
    with store._tx() as conn:
        current = conn.execute(
            "SELECT revision, phase FROM goals WHERE goal_id=?", (goal_id,)
        ).fetchone()
        if (
            not current
            or current["phase"] != "verified"
            or current["revision"] != contract["revision"]
            or policy.working_sha(conn, goal_id) != contract["base_sha"]
        ):
            raise ValueError("challenge_delivery_changed")
        store._append_event(conn, goal_id, "goal.challenged", observation)
        remember._record_challenge(conn, goal_id, observation)
    return {"ok": observation["candidate_passed"], "goal_id": goal_id, **observation}
