---
name: spine-goal
description: Start, inspect or resume a durable OpenSpec goal with Agent Spine. Use when cross-session work, explicit spending limits or independent acceptance is required.
---

# Agent Spine Goal

1. Read `../../commands/spine-goal.md` completely before taking workflow actions.
2. Follow every phase, branch, gate, retry rule, RESULT schema, and stop condition in that file.
3. Apply only the host mappings below. If this file and the canonical workflow differ, the canonical workflow wins.
4. Select the heading matching the current host. You MUST NOT read, follow, or otherwise apply any mapping table headed with a different host's name.

### Codex host adapter mapping

- Use `--host codex`. Present the preview in the current task and ask for missing authorization through Codex user input.

### Claude Code host adapter mapping

- Use `--host claude`. Present the preview and use AskUserQuestion for missing authorization.

### AGY host adapter mapping

- Use `--host agy`. Present the preview in Antigravity. Collect missing authorization in interactive mode or report the blocking decision in headless mode.

### Kimi host adapter mapping

- Use `--host kimi`. Present the preview and collect missing authorization using Kimi's interaction mechanism.

Keep all `npc` state, record, telemetry, gate, archive, and finalization calls exactly as defined by the canonical workflow.
