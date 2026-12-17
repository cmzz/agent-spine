import json

import pytest

from npc.v3 import evolution_suite as suite
from npc.v3.evolution_metrics import ARMS


@pytest.fixture
def frozen(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    root = tmp_path / "private"
    root.mkdir()
    spec = dict(config="detector-v1", max_micros=20, timeout_ms=50,
                artifacts={a: f"revision-{i}" for i, a in enumerate(ARMS)},
                cases={"case-redacted": True, "case-hidden": False})
    (root / "suite.json").write_text(json.dumps(spec))
    (root / "tasks.json").write_text(json.dumps({
        "case-redacted": "example one", "case-hidden": "example two"}))
    plan = suite.preview(root, project)
    return root, project, plan["seal"], plan["run"]


def observations(frozen):
    return [dict(event=f"private-{i}", request=t["request"], artifact=t["artifact"], config=t["config"],
                 answer=t["task"] == "example one", errors=0, cost_micros=3, ms=12)
            for i,t in enumerate(suite.tickets(*frozen))]


def answers(rows):
    return [dict(request=row["request"], answer=row["answer"]) for row in rows]


def test_external_arms_bind_tickets_without_disclosing_labels(frozen):
    root, project, pin, run = frozen
    another = suite.preview(root, project)
    assert another.pop("run") != run
    assert another == dict(seal=pin, requests=8, ceiling_micros=80)
    items = suite.tickets(*frozen)
    assert len({t["request"] for t in items}) == 8
    assert all(set(t) == {"request", "task", "artifact", "config", "timeout_ms"} for t in items)
    assert items[1]["artifact"] == items[4]["artifact"]
    assert "case-hidden" not in json.dumps(items)
    rows = observations(frozen)
    rows[-1].update(answer=None, cost_micros=18)
    report = suite.report(*frozen, answers(rows), measurements=rows[::-1])
    assert report["mode"] == "diagnostic" and report["seal"] == pin
    assert report["arms"]["previous"]["correct"] == 2
    assert report["arms"]["none"]["regressions"] == 1
    assert report["arms"]["none"]["over_budget"]
    assert all(s not in json.dumps(report) for s in
               ("case-hidden", "example one", "revision-0", rows[0]["request"], run, "private-0"))


@pytest.mark.parametrize("field", ["request", "config", "artifact", "arm", "case"])
def test_no_relabelling_or_replay(frozen, field):
    rows = observations(frozen)
    rows[0][field] = rows[1]["request"] if field == "request" else "substitution"
    with pytest.raises(ValueError):
        suite.report(*frozen, answers(rows), measurements=rows)


@pytest.mark.parametrize("name", ["tasks.json", "suite.json"])
def test_recheck_drift_before_dispatch_and_scoring(frozen, name):
    root, project, pin, run = frozen
    rows = observations(frozen)
    file = root / name
    file.write_text(file.read_text().replace("one", "other").replace("detector-v1", "detector-v2"))
    with pytest.raises(ValueError):
        suite.tickets(*frozen)
    with pytest.raises(ValueError):
        suite.report(*frozen, answers(rows), measurements=rows)
    with pytest.raises(ValueError):
        suite.report(root, project, suite.preview(root, project)["seal"], run, answers(rows), measurements=rows)


def test_reject_nested_aliased_or_duplicate_input(frozen):
    root, project, pin, run = frozen
    with pytest.raises(ValueError):
        suite.preview(root, root)
    alias = project / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError):
        suite.preview(alias, project)
    file = root / "tasks.json"
    file.write_text('{"dup":"a", "dup":"b"}')
    with pytest.raises(ValueError, match="duplicate"):
        suite.preview(root, project)
    file.rename(project / "tasks.json")
    file.symlink_to(project / "tasks.json")
    with pytest.raises(ValueError, match="invalid_suite_file"):
        suite.preview(root, project)


def test_same_suite_distinct_runs_and_offline_replay(frozen):
    root, project, pin, _ = frozen
    fresh = (root, project, pin, suite.preview(root, project)["run"])
    a, b = observations(frozen), observations(fresh)
    assert observations(frozen) == a
    assert not {r["request"] for r in a} & {r["request"] for r in b}
    for replies, meter in [(a, a), (a, b), (b, a)]:
        with pytest.raises(ValueError):
            suite.report(*fresh, answers(replies), measurements=meter)
    assert suite.report(*fresh, answers(b), measurements=b) == suite.report(
        *frozen, answers(a), measurements=a)


@pytest.mark.parametrize("bad", [None, "", "0"*31, "x"*32, True])
def test_requires_valid_run(frozen, bad):
    with pytest.raises(ValueError, match="invalid_run"):
        suite.tickets(*frozen[:-1], bad)


@pytest.mark.parametrize("field", ["cost_micros", "ms", "artifact", "case", "config", "event"])
def test_worker_cannot_self_report_measurements(frozen, field):
    rows = observations(frozen)
    replies = answers(rows)
    replies[0][field] = rows[0].get(field, "a")
    with pytest.raises(ValueError, match="invalid_receipt"):
        suite.report(*frozen, replies, measurements=rows)


@pytest.mark.parametrize("bad", ["missing", "event", "request", "answer", "numeric", "extra", "cost"])
def test_unpaired_collector_evidence_is_incomplete(frozen, bad):
    rows = observations(frozen)
    replies = answers(rows)
    if bad == "missing":
        rows.pop()
    elif bad in ("event", "request"):
        rows[0][bad] = rows[1][bad]
    elif bad == "answer":
        rows[0]["answer"] = not replies[0]["answer"]
    elif bad == "numeric":
        rows[0]["answer"] = int(replies[0]["answer"])
    elif bad == "extra":
        rows[0]["case"] = "forced"
    else:
        del rows[0]["cost_micros"]
    with pytest.raises(ValueError):
        suite.report(*frozen, replies, measurements=rows)
