"""Private evaluator arithmetic only. No state writes or promotion authority.

The independent harness, never an evaluated worker, supplies the pinned suite
digest and collected trials. A checksum checks drift, not judge identity.
"""

from .contracts import digest

ARMS = ("none", "previous", "skill", "skill_tool")
_FIELDS = {"arm", "case", "request", "config", "answer", "cost_micros", "ms", "errors"}
_METRICS = ("tp", "tn", "fp", "fn", "timeouts", "errors", "cost_micros", "ms")


def _count(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def _key(value):
    return isinstance(value, str) and 0 < len(value) <= 128 and value.strip() == value


def validate_suite(suite):
    if not isinstance(suite, dict):
        raise ValueError("invalid_suite")
    if set(suite) != {"config", "cases", "max_micros", "timeout_ms", "artifacts"}:
        raise ValueError("invalid_suite")
    cases, artifacts = suite["cases"], suite["artifacts"]
    if (not _key(suite["config"]) or not isinstance(cases, dict)
            or not all(_key(k) and type(v) is bool for k, v in cases.items())
            or set(cases.values()) != {False, True}
            or not isinstance(artifacts, dict) or set(artifacts) != set(ARMS)
            or not all(_key(v) for v in artifacts.values())
            or len(set(artifacts.values())) != len(ARMS)
            or not all(_count(suite[k]) for k in ("max_micros", "timeout_ms"))
            or not suite["timeout_ms"]):
        raise ValueError("invalid_suite")
    return suite


def compare(suite, pinned, observations):
    """One paired, externally labelled binary challenge per case per arm.

    True means a fault was detected. Null means a timeout, always incorrect.
    A missing measurement is invalid, never silently free or a negative result.
    """
    if not isinstance(suite, dict) or digest(suite) != pinned:
        raise ValueError("suite_drift")
    validate_suite(suite)
    cases, artifacts = suite["cases"], suite["artifacts"]
    if type(observations) is not list or len(observations) != len(cases) * len(ARMS):
        raise ValueError("incomplete_matrix")
    totals = {a: dict.fromkeys(_METRICS, 0) for a in ARMS}
    seen, requests, correct = set(), set(), {}
    for row in observations:
        if type(row) is not dict or set(row) != _FIELDS | {"artifact"}:
            raise ValueError("invalid_attempt")
        arm, case, request = row["arm"], row["case"], row["request"]
        if (not all(map(_key, (arm, case, request))) or arm not in ARMS or case not in cases
                or row["config"] != suite["config"] or row["artifact"] != artifacts[arm]
                or request in requests or (arm, case) in seen):
            raise ValueError("unpaired_attempt")
        seen.add((arm, case))
        requests.add(request)
        answer = row["answer"]
        if (answer is not None and type(answer) is not bool
                or not all(_count(row[k]) for k in ("ms", "cost_micros", "errors"))):
            raise ValueError("invalid_measurement")
        m = totals[arm]
        for field in ("ms", "cost_micros", "errors"):
            m[field] += row[field]
        timed_out = answer is None or row["ms"] > suite["timeout_ms"]
        matched = not timed_out and answer == cases[case]
        correct[arm, case] = matched
        if timed_out:
            m["timeouts"] += 1
        else:
            m[("t" if matched else "f") + ("p" if answer else "n")] += 1
    for arm, m in totals.items():
        m["correct"] = m["tp"] + m["tn"]
        m["cases"] = len(cases)
        m["regressions"] = sum(
            correct["previous", k] and not correct[arm, k] for k in cases
        )
        m["over_budget"] = m["cost_micros"] > suite["max_micros"]
    return {"mode": "diagnostic", "suite_digest": pinned, "arms": totals}
