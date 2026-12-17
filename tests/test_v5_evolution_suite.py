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
    pin = suite.preview(root, project)["seal"]
    return root, project, pin


def observations(frozen):
    return [dict(request=t["request"], artifact=t["artifact"], config=t["config"],
                 answer=t["task"] == "example one", errors=0, cost_micros=3, ms=12)
            for t in suite.tickets(*frozen)]


def test_external_arms_bind_tickets_without_disclosing_labels(frozen):
    root, project, pin = frozen
    assert suite.preview(root, project) == dict(seal=pin, requests=8, ceiling_micros=80)
    items = suite.tickets(*frozen)
    assert len({t["request"] for t in items}) == 8
    assert all(set(t) == {"request", "task", "artifact", "config", "timeout_ms"} for t in items)
    assert items[1]["artifact"] == items[4]["artifact"]
    assert "case-hidden" not in json.dumps(items)
    rows = observations(frozen)
    rows[-1].update(answer=None, cost_micros=18)
    report = suite.report(*frozen, rows[::-1])
    assert report["mode"] == "diagnostic" and report["seal"] == pin
    assert report["arms"]["previous"]["correct"] == 2
    assert report["arms"]["none"]["regressions"] == 1
    assert report["arms"]["none"]["over_budget"]
    assert all(s not in json.dumps(report) for s in
               ("case-hidden", "example one", "revision-0", rows[0]["request"]))


@pytest.mark.parametrize("field", ["request", "config", "artifact", "arm", "case"])
def test_no_relabelling_or_replay(frozen, field):
    rows = observations(frozen)
    rows[0][field] = rows[1]["request"] if field == "request" else "substitution"
    with pytest.raises(ValueError):
        suite.report(*frozen, rows)


@pytest.mark.parametrize("name", ["tasks.json", "suite.json"])
def test_recheck_drift_before_dispatch_and_scoring(frozen, name):
    root, project, pin = frozen
    rows = observations(frozen)
    file = root / name
    file.write_text(file.read_text().replace("one", "other").replace("detector-v1", "detector-v2"))
    with pytest.raises(ValueError):
        suite.tickets(*frozen)
    with pytest.raises(ValueError):
        suite.report(*frozen, rows)
    with pytest.raises(ValueError):
        suite.report(root, project, suite.preview(root, project)["seal"], rows)


def test_reject_nested_aliased_or_duplicate_input(frozen):
    root, project, pin = frozen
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
