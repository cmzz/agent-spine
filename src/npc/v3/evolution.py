"""Offline, project-bound Skill and checker proposals. Never run generated code."""

from . import contracts, learning

# A closed vocabulary: neither examples nor callers supply expressions.
_RULES = {
    "recovery": (("effect_count", "equals", 1), ("receipt_count", "equals", 1),
                 ("pending_count", "equals", 0)),
    "migration": (("lost_rows", "equals", 0), ("rollback_errors", "equals", 0),
                  ("second_start_errors", "equals", 0)),
    "regression": (("reproduced_before", "equals", 1), ("regressions", "equals", 0),
                   ("valid_controls", "at_least", 1)),
    "scoped-change": (("outside_scope", "equals", 0), ("uncovered_requirements", "equals", 0),
                      ("unaffected_checks", "at_least", 1)),
    "verified-change": (("revision_checked", "equals", 1),),
    "verified-repair": (("original_rejections_replayed", "at_least", 1),),
    "verified-comparison": (("matched_cases", "at_least", 1), ("worse_cases", "equals", 0)),
}


def _compile(candidate):
    method = candidate["method"]
    rules = [
        {"field": field, "op": op, "target": target}
        for move in [method, *candidate["actions"]]
        for field, op, target in _RULES[move]
    ]
    tool = {
        "name": f"check-{method}",
        "runtime": "npc.integer-rules.v1",
        "permissions": [],
        "rules": rules,
    }
    skill = candidate["body"] + (
        f"\nUse {tool['name']} only on independent aggregate counts. "
        "Missing observations are inconclusive. This checker cannot approve deployment.\n"
    )
    plan = {
        "schema": 1,
        "mode": "preview",
        "candidate": candidate["id"],
        "evidence_digest": contracts.digest(sorted(candidate["evidence"])),
        "files": {"SKILL.md": skill, "tool.json": tool},
    }
    return {**plan, "digest": contracts.digest(plan)}


def _check(tool, facts):
    rules = tool["rules"]
    if type(facts) is not dict or set(facts) - {r["field"] for r in rules}:
        raise ValueError("invalid_observations")
    missing, failed = [], []
    for rule in rules:
        key = rule["field"]
        if key not in facts:
            missing.append(key)
            continue
        value = facts[key]
        if type(value) is not int or not 0 <= value <= 2**53 - 1:
            raise ValueError("invalid_observations")
        if rule["op"] == "equals":
            ok = value == rule["target"]
        elif rule["op"] == "at_least":
            ok = value >= rule["target"]
        else:
            raise ValueError("invalid_operation")
        if not ok:
            failed.append(key)
    verdict = "failed" if failed else "incomplete" if missing else "consistent"
    return {"result": verdict, "missing": missing, "failed": failed}


def compose(store, repo, key, *, facts=None, expect_digest=None):
    """Recompile from current evidence even for replays. No activation or trial credit."""
    with store._ro() as conn:
        _, _, candidate, _ = learning._verified_candidate(conn, repo, key)
        package = _compile(candidate)
        if facts is None and expect_digest is None:
            return package
        if not expect_digest or expect_digest != package["digest"]:
            raise ValueError("evolution_digest_mismatch")
        return {
            "mode": "diagnostic",
            "digest": expect_digest,
            **_check(package["files"]["tool.json"], facts),
        }
