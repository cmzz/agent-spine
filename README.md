> **This repository is archived.** Agent Spine has been renamed to **Kapi** and continues at **https://github.com/cmzz/kapi** (Kapi 1.0 = Agent Spine 5.0).
>
> **本仓库已归档。** Agent Spine 已更名为 **Kapi**，后续开发在 **https://github.com/cmzz/kapi**（Kapi 1.0 即 Agent Spine 5.0）。

<div align="center">

# Agent Spine

**Durable, independently verified delivery for AI coding agents.**

Give Claude Code, Codex, OpenCode or any coding agent a goal that survives closed chats, crashed processes and host switches — and only call it done when an independent verifier says so.

[![Version](https://img.shields.io/badge/version-5.0.0-blue)](docs/release-5.0.0.md)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Spec-driven](https://img.shields.io/badge/spec-OpenSpec-8A2BE2)](openspec/)

[Quickstart](#quickstart) · [How it works](#how-it-works) · [Executors](#bring-your-own-agent) · [Docs](#documentation) · [Roadmap](docs/roadmap.md) · [中文](README.zh-CN.md)

</div>

---

## Why Agent Spine

Coding agents are good at writing code. They are not good at owning a delivery:

| Problem | What usually happens | What Spine does |
| --- | --- | --- |
| **Self-grading** | The agent that wrote the code also declares it "done". | Generation and verification are always separate. A goal is delivered only when an **independent oracle** passes on a clean checkout of the candidate commit. |
| **Lost state** | Close the chat, restart the process, or switch from Claude Code to Codex — the task is gone. | Goals, plans, attempts and evidence live in a local SQLite store. A daemon resumes the **same goal** after restarts and across hosts. |
| **Scope creep** | The agent edits tests, configs or files it was never meant to touch. | Each attempt runs in an isolated Git worktree with an explicit **write scope** and **protected paths**. Tampering fails the attempt. |
| **Runaway spend** | Long autonomous loops burn budget with no hard stop. | A dollar **ledger** reserves before dispatch and settles after. Hard caps per attempt, per day and per goal; unknown cost is never treated as free. |
| **No continuity** | The next change silently breaks what was delivered last week. | **Version series** carry commitments forward and re-verify every still-valid requirement on each new version. |

Agent Spine is **not another coding agent**. It is the harness around them: it holds the goal, the budget and the evidence, and lets whichever agent you prefer do the implementation.

## Highlights

- **Durable goals** — one OpenSpec change, one goal, one auditable trail. Resume after closed sessions, crashes and machine restarts.
- **Generation ⊥ verification** — the worker never approves itself. Optional model review must come from a different vendor than the worker.
- **Spec-driven** — required behaviour is defined as [OpenSpec](https://github.com/Fission-AI/OpenSpec) scenarios; the oracle reports per-scenario evidence.
- **Isolated execution** — Git worktrees, write scopes, protected paths and a clean-checkout oracle.
- **Hard budgets** — reserve → dispatch → settle accounting with provable cost floors parsed from each agent's own usage stream.
- **Bring your own agent** — 20 built-in executor profiles: Claude Code, Codex, OpenCode, Antigravity, Qwen Code, Kimi Code, T3 Code, Aider, OpenAI-compatible HTTP and more.
- **Host-agnostic** — drive the same goal from Claude Code, Codex, Antigravity or Kimi Code plugins, or from the plain CLI.
- **Version series & challenge** — continue the next change from a verified version; re-test old deliveries against new hold-out cases without rewriting their original sign-off.
- **Remember + Improve** *(5.0, opt-in)* — every finished task leaves structured memory; methods proven to help future tasks in A/B/C controlled trials can be promoted into project-private skills.

## Quickstart

Requires Python 3.11+, Git and [uv](https://docs.astral.sh/uv/). The package and command are both called `npc`.

```bash
git clone https://github.com/cmzz/agent-spine.git
cd agent-spine
uv tool install --from . npc
npc --version      # npc 5.0.0
npc doctor         # checks git, openspec, codex, claude, ...
```

Then, inside the repository you want to work on:

```bash
# 1. See which executors are available and configured
npc router list

# 2. Preview a durable goal bound to an OpenSpec change
npc goal create --host cli --change add-export --request-id export-1 \
  --title "CSV export" --objective "Users can export reports as CSV" \
  --write-scope src/export --verifier-cmd "python3 judge.py" --protected-path judge.py \
  --generator codex --verifier deepseek \
  --total-budget-usd 10 --daily-budget-usd 2 --preview

# 3. Confirm with the digest returned by the preview
npc goal create ... --expect-digest "$DIGEST"

# 4. Plan, start, and hand the goal to the daemon
npc goal add-task --host cli --goal-id "$GOAL_ID" --task-key export --subject "Implement CSV export" --description "..."
npc goal start    --host cli --goal-id "$GOAL_ID" --plan-digest "$PLAN_DIGEST" --start-key "$START_KEY"
npc daemon run --goal-id "$GOAL_ID"

# 5. Check progress at any time, from any host
npc goal digest --host cli --goal-id "$GOAL_ID" --format markdown
npc goal dashboard           # local Mission Control view
```

Preview and confirm are deliberate: the digest pins exactly what you authorised — base commit, scenarios, scope, oracle, executors and budget. If anything changes, the confirm step refuses.

> **Prefer to stay inside your agent?** Install the plugin below and run `/spine-goal` (Claude Code) or `$agent-spine:spine-goal` (Codex). The plugin collects inputs and shows evidence; the daemon does the work.

## Use it from your agent

| Host | Install | Entry point |
| --- | --- | --- |
| **Claude Code** | `claude plugin marketplace add "$(pwd)"` then `claude plugin install agent-spine@agent-spine --scope user` | `/spine-goal`, `/spine-run`, `/spine-spec` |
| **Codex** | `codex plugin marketplace add "$(pwd)"` then `codex plugin add agent-spine@agent-spine` | `$agent-spine:spine-goal` |
| **Antigravity** | `python3 scripts/build_goal_plugin.py --out "$DIR" && agy plugin install "$DIR"` | `spine-goal` skill |
| **Kimi Code** | `/plugins` → select `plugins/agent-spine` | `spine-goal` |

All hosts share the same CLI and the same goal store, so you can start a goal in Claude Code and inspect or approve it from Codex. See [INSTALL.md](INSTALL.md) for upgrades and rollback.

## How it works

```mermaid
flowchart LR
    H["Host<br/>Claude Code · Codex · Antigravity · Kimi · CLI"] -->|"goal create / approve"| S[("Goal store<br/>SQLite")]
    S --> D["npc daemon<br/>single scheduler"]
    D -->|"reserve budget"| L[("Ledger")]
    D -->|"dispatch in isolated worktree"| W["Worker<br/>codex · claude · opencode · ..."]
    W -->|"candidate commit"| O["Independent oracle<br/>clean checkout · per-scenario evidence"]
    O -->|"pass / fail"| D
    W -->|"usage stream"| L
    D -->|"verified version + receipt"| S
    S -->|"digest / series / dashboard"| H
```

1. **Commit** — the host previews a goal (OpenSpec change, scope, oracle, executors, budget) and confirms it with a digest.
2. **Plan** — tasks are added with stable keys and atomically started.
3. **Dispatch** — the daemon reserves budget and runs the worker in an isolated worktree under the write scope.
4. **Verify** — the oracle runs on a clean checkout of the candidate commit and returns per-scenario evidence. Protected-path tampering, scope violations and stale results are rejected.
5. **Settle** — actual cost is parsed from the agent's own usage stream and settled against the reservation. If cost cannot be proven, it stays at the reservation.
6. **Deliver** — only a verified commit with a matching receipt becomes the delivered version. Spine hands back evidence; it does not push, merge or archive on its own.

## Bring your own agent

`npc router list` shows what is configured in your project. Built-in profiles:

| Kind | Profiles |
| --- | --- |
| Coding-agent CLIs | `claude` (`cc`), `codex`, `opencode`, `agy` (Antigravity), `qwen-code`, `kimi-code`, `qoder`, `aider`, `dsh` |
| Managed / desktop | `t3code` (T3 Code threads), `zcode` (explicit desktop hand-off) |
| Direct model APIs | `deepseek`, `deepseek-r1`, `qwen`, `kimi`, `glm`, `minimax`, `mimo`, `gpt` (any OpenAI-compatible endpoint) |
| Local | `ollama` |

Profiles are configured per project in `.npc/v3-router.toml` (falling back to `~/.config/npc/v3-router.toml`):

```toml
[goal]
generator = "codex"
verifier  = "deepseek"
daily_budget_usd = 2
total_budget_usd = 10

[changes.export]
oracle_cmd     = "python3 judge.py"
protected_path = ["judge.py"]
write_scope    = ["src/export"]
```

New CLI agents that speak a supported stream protocol can be added with `adapter = "cli"`, `cli_bin`, `protocol` and pricing — no code changes. Credentials are referenced by environment-variable name only.

## Two ways to work

| | **Durable goals** (`npc goal`, `/spine-goal`) | **Classic run** (`/spine-run`) |
| --- | --- | --- |
| Best for | Long-running deliveries that must survive restarts and host switches | Interactive, in-session implementation of a list of OpenSpec changes |
| Scheduler | `npc daemon` | Your host session |
| Verification | Independent oracle on clean checkout | Independent cross-model review (`npc review run`), archive gate on `blocking == 0` |
| State | SQLite goal store | `~/task_log/<project>/` run directory |

Both share the same principle: the worker never signs off its own work.

## Self-improvement, honestly

Spine 5.0 adds **Remember + Improve**. It is off by default and deliberately conservative:

- **Automatic:** structured memory for every finished task (goal, path taken, failed attempts, the fix that worked, evidence, cost); drafting candidate skills when two independent tasks or a before/after comparison support the same method; matching at most one skill to similar tasks; demoting on regression.
- **Requires your authorisation:** A/B/C controlled trials (`npc learn evaluate`: baseline vs. baseline + skill vs. baseline + equal-length irrelevant text, same model and budget) and staged rollout (`npc learn rollout`: shadow → canary 10/25/50% → active).
- **Not yet proven:** the only real trial so far showed no measurable gain. Whether a team using Spine for six months gets faster, cheaper and more reliable is an open question we intend to answer with data, not claims.

See [docs/learning.md](docs/learning.md) and [docs/skill-trial.md](docs/skill-trial.md).

## Design principles

1. **Generation ⊥ verification.** The executor never approves its own work. Model reviewers must be from a different vendor.
2. **Structured records are the truth.** Decisions branch on JSON from `npc`, not on agent prose.
3. **Fail closed.** Unknown cost settles at the reservation; ambiguous evidence is not a pass; unparseable streams are never "free".
4. **Cheap models execute, premium models decide.** Low-cost models may generate code; orchestration and verification stay on stronger models.
5. **The human authorises, the daemon executes.** Preview → digest → confirm for every commitment, budget change and executor switch.

Full text: [docs/principles.md](docs/principles.md).

## Project status

| Area | Status |
| --- | --- |
| Durable goals, daemon recovery, independent oracle, ledger | Stable since 3.x; used for this repository's own development |
| Version series & challenge | Stable since 4.x |
| Executor profiles | Built in; real-world recovery behaviour should be validated per executor |
| Remember + Improve | New in 5.0, opt-in, benefit not yet demonstrated |
| Known debt | Usage-stream accounting (`router.py`) and read-only directive detection (`remember.py`) are large and scheduled for slimming in 5.0.x — see [roadmap](docs/roadmap.md) |

## Documentation

| Topic | Link |
| --- | --- |
| Install, upgrade, rollback | [INSTALL.md](INSTALL.md) |
| Durable goal workflow | [plugins/agent-spine/commands/spine-goal.md](plugins/agent-spine/commands/spine-goal.md) |
| Executor configuration | [plugins/agent-spine/README.md](plugins/agent-spine/README.md) |
| Version series, migration | [docs/series.md](docs/series.md) |
| Project learning, controlled trials | [docs/learning.md](docs/learning.md) · [docs/skill-trial.md](docs/skill-trial.md) |
| Read-only collaboration probes | [docs/collaboration.md](docs/collaboration.md) |
| Classic run workflow | [docs/usage.md](docs/usage.md) · [spine-run](plugins/agent-spine/commands/spine-run.md) |
| CLI contract | [docs/cli.md](docs/cli.md) |
| Architecture & decisions | [docs/design.md](docs/design.md) · [docs/principles.md](docs/principles.md) |
| Releases & roadmap | [docs/release-5.0.0.md](docs/release-5.0.0.md) · [docs/roadmap.md](docs/roadmap.md) |

Most in-depth documentation is currently written in Chinese; English translations are welcome.

## Development

```bash
uv sync --locked
uv run pytest -q
uv run npc --version
```

Behaviour changes to Spine itself go through OpenSpec (`openspec/changes/`) and must ship with tests. Tests isolate state with `tmp_path` and fake subprocesses; they never touch your real `~/task_log`, goal store or agent credentials.

## Contributing

Issues and pull requests are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md). Please:

- describe the behaviour change as an OpenSpec change or a clear scenario,
- add or update tests under `tests/`,
- keep the core invariants in [docs/principles.md](docs/principles.md) intact.

## Acknowledgements

Agent Spine started from [winewei/agent-spine](https://github.com/winewei/agent-spine) (the original `npc` CLI, v1.x) and has since evolved independently. Thanks to winewei for the original design and code.

## License

[MIT](LICENSE)
