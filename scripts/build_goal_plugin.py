"""Build a goal-only native Antigravity plugin from the canonical workflow."""

import argparse
import json
from pathlib import Path


def build(out: Path) -> None:
    root = Path(__file__).resolve().parents[1] / "plugins" / "agent-spine"
    manifest = json.loads((root / ".claude-plugin/plugin.json").read_text())
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("Use a new or empty output directory")
    out.mkdir(parents=True, exist_ok=True)
    (out / ".antigravity-plugin").mkdir()
    (out / ".antigravity-plugin/plugin.json").write_text(json.dumps({
        "name": manifest["name"], "version": manifest["version"],
        "description": "OpenSpec goals with independent verification.",
        "skills": ["./skills/spine-goal"],
    }, indent=2) + "\n")
    target = out / "skills/spine-goal"
    (target / "references").mkdir(parents=True)
    source = (root / "skills/spine-goal/SKILL.md").read_text()
    (target / "SKILL.md").write_text(source.replace("../../commands/", "references/"))
    (target / "references/spine-goal.md").write_bytes((root / "commands/spine-goal.md").read_bytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    build(parser.parse_args().out)
