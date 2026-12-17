"""Freeze external four-arm diagnostics. No model calls, trial credit or activation.

The evaluator owns the private directory and dispatches one blind ticket at a
time. A digest detects drift, not who collected an observation.
"""

import json
import re
import secrets
from pathlib import Path

from . import oracle
from .contracts import digest
from .evolution_metrics import ARMS, compare, validate_suite


def _freeze(directory, repo):
    root, project = Path(directory), Path(repo).resolve(strict=True)
    if root.is_symlink() or not project.is_dir():
        raise ValueError("external_suite_required")
    root = root.resolve(strict=True)
    if root.is_relative_to(project) or project.is_relative_to(root):
        raise ValueError("external_suite_required")
    files = {"suite.json", "tasks.json"}
    if not root.is_dir() or {p.name for p in root.iterdir()} != files:
        raise ValueError("unexpected_suite_files")
    data = {}
    for name in sorted(files):
        path = root / name
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("invalid_suite_file")
        with path.open("rb") as f:
            raw = f.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError("suite_too_large")
        data[name] = json.loads(raw, object_pairs_hook=oracle._object)
    suite, tasks = data["suite.json"], data["tasks.json"]
    plan = validate_suite(suite)
    if (type(tasks) is not dict or set(tasks) != set(plan["cases"])
            or not all(type(t) is str and t.strip() == t and t for t in tasks.values())
            or len(set(tasks.values())) != len(tasks)):
        raise ValueError("invalid_external_tasks")
    seal = digest(["external-evaluation-v1", str(project), plan, tasks])
    return seal, plan, tasks


def preview(directory, repo):
    """Give the evaluator a pin and cost ceiling without leaking the answer key."""
    pin, plan, tasks = _freeze(directory, repo)
    return {"seal": pin, "run": secrets.token_hex(16), "requests": len(tasks) * len(ARMS),
            "ceiling_micros": len(ARMS) * plan["max_micros"]}


def _pinned(directory, repo, pin):
    seal, plan, tasks = _freeze(directory, repo)
    if pin != seal:
        raise ValueError("external_suite_drift")
    return plan, tasks


def _assignments(tasks, pin, run):
    if type(run) is not str or not re.fullmatch(r"[a-f0-9]{32}", run):
        raise ValueError("invalid_run")
    # Rotate order to avoid systematically running the tool arm last.
    for i, case in enumerate(sorted(tasks)):
        for j in range(len(ARMS)):
            arm = ARMS[(i + j) % len(ARMS)]
            request = digest(["four-arm-request-v2", pin, run, arm, case])
            yield request, arm, case


def tickets(directory, repo, pin, run):
    """Evaluator-only dispatch plan. Never send a runner the suite or labels."""
    plan, tasks = _pinned(directory, repo, pin)
    return [
        {"request": request, "task": tasks[case], "config": plan["config"],
         "artifact": plan["artifacts"][arm], "timeout_ms": plan["timeout_ms"]}
        for request, arm, case in _assignments(tasks, pin, run)
    ]


def report(directory, repo, pin, run, receipts, *, measurements):
    """Pair answers to independent collector events. Neither source chooses a label.

    The caller owns the collector trust boundary. These checks cannot authenticate
    the collector, settle a charge or credit a repeated diagnostic as a new run.
    """
    plan, tasks = _pinned(directory, repo, pin)
    mapping = {req: (arm, case) for req, arm, case in _assignments(tasks, pin, run)}
    if any(type(batch) is not list or len(batch) != len(mapping)
           for batch in (receipts, measurements)):
        raise ValueError("incomplete_matrix")
    answers = {}
    for receipt in receipts:
        if (type(receipt) is not dict or set(receipt) != {"request", "answer"}
                or type(receipt["request"]) is not str or receipt["request"] not in mapping
                or receipt["request"] in answers
                or (receipt["answer"] is not None and type(receipt["answer"]) is not bool)):
            raise ValueError("invalid_receipt")
        answers[receipt["request"]] = receipt["answer"]

    recorded = set()
    fields = {"event", "request", "answer", "artifact", "config", "errors", "cost_micros", "ms"}
    rows = []
    for record in measurements:
        if type(record) is not dict or set(record) != fields:
            raise ValueError("invalid_measurement")
        request, event = record["request"], record["event"]
        if (type(event) is not str or not event or len(event) > 128 or event.strip() != event
                or event in recorded or type(request) is not str or request not in mapping
                or record["answer"] is not answers[request]):
            raise ValueError("unpaired_measurement")
        recorded.add(event)
        arm, case = mapping.pop(request)
        rows.append({**{k: record[k] for k in fields - {"event"}}, "arm": arm, "case": case})
    return {**compare(plan, digest(plan), rows), "seal": pin}
