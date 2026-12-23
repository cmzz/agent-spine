<div align="center">

# Agent Spine

**为 AI 编程 Agent 提供可持续、经独立验收的交付。**

把一个目标交给 Claude Code、Codex、OpenCode 或任意编程 Agent：关掉聊天、进程崩溃、换了宿主都能继续，并且只有独立验收通过才算完成。

[![Version](https://img.shields.io/badge/version-5.0.0-blue)](docs/release-5.0.0.md)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Spec-driven](https://img.shields.io/badge/spec-OpenSpec-8A2BE2)](openspec/)

[快速开始](#快速开始) · [工作原理](#工作原理) · [执行端](#接入你自己的-agent) · [文档](#文档) · [路线图](docs/roadmap.md) · [English](README.md)

</div>

---

## 为什么需要 Agent Spine

编程 Agent 擅长写代码，但不擅长对一次交付负责：

| 问题 | 通常的情况 | Spine 的做法 |
| --- | --- | --- |
| **自己给自己打分** | 写代码的 Agent 自己宣布"完成了"。 | 生成与验收永远分离。只有**独立验收程序**在候选提交的干净检出上通过，目标才算交付。 |
| **状态丢失** | 关掉聊天、进程重启、从 Claude Code 换到 Codex，任务就没了。 | 目标、计划、尝试和证据存在本地 SQLite 目标库。守护进程在重启后、跨宿主继续**同一个目标**。 |
| **越界修改** | Agent 改了测试、配置或本不该碰的文件。 | 每次尝试在隔离的 Git 工作树中执行，限定**写入范围**和**受保护路径**，篡改即判失败。 |
| **费用失控** | 长时间自主循环烧钱，没有硬性刹车。 | 美元**账本**派发前预留、结束后结算。按单次、单日、整个目标设置硬上限，费用不明时绝不当作免费。 |
| **缺乏延续** | 下一次变更悄悄破坏了上周已交付的功能。 | **版本接续**带着承诺向前走，每个新版本都重新验收仍然有效的全部要求。 |

Agent Spine **不是又一个编程 Agent**，而是套在它们外面的调度与验收层：它持有目标、预算和证据，具体实现交给你喜欢的任意 Agent。

## 主要特性

- **持久目标**：一个 OpenSpec 变更对应一个目标、一条可审计记录。聊天关闭、崩溃、机器重启后都能恢复。
- **生成与验收分离**：执行者永远不能批准自己。可选的模型复审必须来自与执行者不同的厂商。
- **规格驱动**：需要的行为用 [OpenSpec](https://github.com/Fission-AI/OpenSpec) 场景定义，验收程序逐场景回报证据。
- **隔离执行**：Git 工作树、写入范围、受保护路径，验收在干净检出上进行。
- **硬预算**："预留 → 派发 → 结算"记账，费用下界从各 Agent 自身的用量流中解析。
- **接入任意 Agent**：内置 20 个执行端配置，包括 Claude Code、Codex、OpenCode、Antigravity、Qwen Code、Kimi Code、T3 Code、Aider、OpenAI 兼容接口等。
- **不绑定宿主**：可从 Claude Code、Codex、Antigravity、Kimi Code 插件或纯命令行操作同一个目标。
- **版本接续与复测**：从已验收版本继续下一项变更；用新的外置用例复测旧交付，不改写其原始签收。
- **记忆与改进**（5.0，需手动开启）：每个任务结束都留下结构化记忆；经 A/B/C 对照证明能改善后续任务的方法，可以晋升为项目私有技能。

## 快速开始

需要 Python 3.11+、Git 和 [uv](https://docs.astral.sh/uv/)。Python 包名和命令名都是 `npc`。

```bash
git clone https://github.com/cmzz/agent-spine.git
cd agent-spine
uv tool install --from . npc
npc --version      # npc 5.0.0
npc doctor         # 检查 git、openspec、codex、claude 等依赖
```

然后在要开发的仓库里：

```bash
# 1. 查看可用并已配置的执行端
npc router list

# 2. 预览一个绑定 OpenSpec 变更的持久目标
npc goal create --host cli --change add-export --request-id export-1 \
  --title "CSV 导出" --objective "用户可以把报表导出为 CSV" \
  --write-scope src/export --verifier-cmd "python3 judge.py" --protected-path judge.py \
  --generator codex --verifier deepseek \
  --total-budget-usd 10 --daily-budget-usd 2 --preview

# 3. 用预览返回的摘要确认
npc goal create ... --expect-digest "$DIGEST"

# 4. 登记计划、启动，交给守护进程
npc goal add-task --host cli --goal-id "$GOAL_ID" --task-key export --subject "实现 CSV 导出" --description "..."
npc goal start    --host cli --goal-id "$GOAL_ID" --plan-digest "$PLAN_DIGEST" --start-key "$START_KEY"
npc daemon run --goal-id "$GOAL_ID"

# 5. 随时、从任意宿主查看进展
npc goal digest --host cli --goal-id "$GOAL_ID" --format markdown
npc goal dashboard           # 本地 Mission Control 看板
```

先预览、再确认是有意为之：摘要锁定了你实际授权的内容，包括起始提交、场景、范围、验收程序、执行端和预算。任何一项变了，确认都会被拒绝。

> **想留在 Agent 里操作？** 安装下面的插件后，在 Claude Code 中运行 `/spine-goal`，在 Codex 中运行 `$agent-spine:spine-goal`。插件负责收集输入、展示证据，实际工作由守护进程完成。

## 在 Agent 中使用

| 宿主 | 安装 | 入口 |
| --- | --- | --- |
| **Claude Code** | `claude plugin marketplace add "$(pwd)"`，再 `claude plugin install agent-spine@agent-spine --scope user` | `/spine-goal`、`/spine-run`、`/spine-spec` |
| **Codex** | `codex plugin marketplace add "$(pwd)"`，再 `codex plugin add agent-spine@agent-spine` | `$agent-spine:spine-goal` |
| **Antigravity** | `python3 scripts/build_goal_plugin.py --out "$DIR" && agy plugin install "$DIR"` | `spine-goal` 技能 |
| **Kimi Code** | `/plugins` → 选择 `plugins/agent-spine` | `spine-goal` |

所有宿主共用同一个 CLI 和同一个目标库：可以在 Claude Code 里创建目标，再到 Codex 里查看或审批。升级与回退见 [INSTALL.md](INSTALL.md)。

## 工作原理

```mermaid
flowchart LR
    H["宿主<br/>Claude Code · Codex · Antigravity · Kimi · CLI"] -->|"创建 / 审批目标"| S[("目标库<br/>SQLite")]
    S --> D["npc daemon<br/>唯一调度者"]
    D -->|"预留预算"| L[("账本")]
    D -->|"在隔离工作树中派发"| W["执行端<br/>codex · claude · opencode · ..."]
    W -->|"候选提交"| O["独立验收<br/>干净检出 · 逐场景证据"]
    O -->|"通过 / 失败"| D
    W -->|"用量流"| L
    D -->|"已验收版本 + 回执"| S
    S -->|"简报 / 版本历史 / 看板"| H
```

1. **承诺**：宿主预览目标（OpenSpec 变更、范围、验收程序、执行端、预算），并用摘要确认。
2. **计划**：用稳定的任务键登记任务，原子性启动。
3. **派发**：守护进程预留预算，在隔离工作树中按写入范围运行执行端。
4. **验收**：验收程序在候选提交的干净检出上运行，逐场景返回证据。篡改受保护路径、越出范围、过期结果一律拒绝。
5. **结算**：从 Agent 自身的用量流解析实际费用，与预留额结算；无法证明的费用按预留额记账。
6. **交付**：只有带匹配回执的已验收提交才成为交付版本。Spine 只交回证据，不会自行推送、合并或归档。

## 接入你自己的 Agent

`npc router list` 列出当前项目的配置。内置执行端：

| 类型 | 配置名 |
| --- | --- |
| 编程 Agent 命令行 | `claude`（`cc`）、`codex`、`opencode`、`agy`（Antigravity）、`qwen-code`、`kimi-code`、`qoder`、`aider`、`dsh` |
| 托管 / 桌面 | `t3code`（T3 Code 线程）、`zcode`（显式桌面交接） |
| 直连模型接口 | `deepseek`、`deepseek-r1`、`qwen`、`kimi`、`glm`、`minimax`、`mimo`、`gpt`（任意 OpenAI 兼容接口） |
| 本地 | `ollama` |

执行端按项目配置在 `.npc/v3-router.toml`（缺失时读取 `~/.config/npc/v3-router.toml`）：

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

使用已支持流协议的新命令行 Agent，可通过 `adapter = "cli"`、`cli_bin`、`protocol` 和价格配置接入，无需改代码。凭据只引用环境变量名。

## 两种工作方式

| | **持久目标**（`npc goal`、`/spine-goal`） | **经典运行**（`/spine-run`） |
| --- | --- | --- |
| 适用 | 需要跨重启、跨宿主的长周期交付 | 在会话内交互式实现一组 OpenSpec 变更 |
| 调度者 | `npc daemon` | 你的宿主会话 |
| 验收 | 在干净检出上运行独立验收程序 | 跨模型独立复审（`npc review run`），归档门槛为 `blocking == 0` |
| 状态 | SQLite 目标库 | `~/task_log/<项目>/` 运行目录 |

两者遵循同一原则：执行者永远不给自己签收。

## 关于自我改进，实话实说

Spine 5.0 新增**记忆与改进**，默认关闭，有意保守：

- **自动完成**：每个结束的任务都写结构化记忆（目标、实际路径、失败尝试、真正生效的修复、证据、费用）；两个独立任务或一次前后对照支持同一方法时起草候选技能；为相似任务最多匹配一条技能；出现退步时降级。
- **需要你授权**：A/B/C 对照试验（`npc learn evaluate`：原流程 vs 原流程加技能 vs 原流程加等长无关材料，同模型同预算），以及逐步放量（`npc learn rollout`：只观察 → 10/25/50% 放量 → 正式启用）。
- **尚未证明**：目前唯一一次真实试验没有测出收益。用 Spine 六个月的团队是否更快、更省、更稳，我们打算用数据回答，而不是宣传。

详见 [docs/learning.md](docs/learning.md) 与 [docs/skill-trial.md](docs/skill-trial.md)。

## 设计原则

1. **生成与验收分离**：执行者永远不批准自己的工作，模型复审必须来自不同厂商。
2. **以结构化记录为准**：决策依据 `npc` 输出的 JSON，而不是 Agent 的自述。
3. **失败即关闭**：费用不明按预留额结算；证据含糊不算通过；看不懂的用量流绝不当作免费。
4. **廉价模型执行，强模型决策**：低价模型可以生成代码，编排和验收留在更强的模型上。
5. **人授权，守护进程执行**：每一项承诺、预算变更、执行端切换都经过"预览 → 摘要 → 确认"。

完整内容见 [docs/principles.md](docs/principles.md)。

## 项目状态

| 范围 | 状态 |
| --- | --- |
| 持久目标、守护进程恢复、独立验收、账本 | 3.x 起稳定，本仓库自身开发即使用它 |
| 版本接续与复测 | 4.x 起稳定 |
| 执行端配置 | 已内置；各执行端的真实中断恢复需逐个验证 |
| 记忆与改进 | 5.0 新增，需手动开启，收益尚未证明 |
| 已知技术债 | 用量流计费（`router.py`）和只读指令识别（`remember.py`）体量过大，计划在 5.0.x 瘦身，见[路线图](docs/roadmap.md) |

## 文档

| 主题 | 链接 |
| --- | --- |
| 安装、升级、回退 | [INSTALL.md](INSTALL.md) |
| 持久目标操作 | [plugins/agent-spine/commands/spine-goal.md](plugins/agent-spine/commands/spine-goal.md) |
| 执行端配置 | [plugins/agent-spine/README.md](plugins/agent-spine/README.md) |
| 版本接续与迁移 | [docs/series.md](docs/series.md) |
| 项目学习与对照试验 | [docs/learning.md](docs/learning.md) · [docs/skill-trial.md](docs/skill-trial.md) |
| 只读协作探针 | [docs/collaboration.md](docs/collaboration.md) |
| 经典运行流程 | [docs/usage.md](docs/usage.md) · [spine-run](plugins/agent-spine/commands/spine-run.md) |
| CLI 契约 | [docs/cli.md](docs/cli.md) |
| 架构与决策 | [docs/design.md](docs/design.md) · [docs/principles.md](docs/principles.md) |
| 发布说明与路线图 | [docs/release-5.0.0.md](docs/release-5.0.0.md) · [docs/roadmap.md](docs/roadmap.md) |

## 开发

```bash
uv sync --locked
uv run pytest -q
uv run npc --version
```

Spine 自身的行为变更走 OpenSpec（`openspec/changes/`），并且必须附带测试。测试用 `tmp_path` 隔离状态、用假子进程替代外部命令，不会碰到你真实的 `~/task_log`、目标库或 Agent 凭据。

## 参与贡献

欢迎提交 Issue 和 Pull Request，详见 [CONTRIBUTING.md](CONTRIBUTING.md)。请：

- 把行为变更写成 OpenSpec 变更或清晰的场景；
- 在 `tests/` 下补充或更新测试；
- 不要破坏 [docs/principles.md](docs/principles.md) 中的核心不变量。

## 致谢

Agent Spine 起源于 [winewei/agent-spine](https://github.com/winewei/agent-spine)（最初的 `npc` CLI 1.x），此后独立演进。感谢 winewei 的最初设计与代码。

## 许可证

[MIT](LICENSE)
