# agent-spine plugin

## 5.0.0 正式版

[项目学习](../../docs/learning.md)默认关闭。独立试验通过的建议仅对所属项目、角色和执行配置有效。初次规划按 [spine-goal](commands/spine-goal.md) 读取可用建议。[协作试验](../../docs/collaboration.md)只读，当前支持本地受控探针。常规目标保持原有单写者和终验方式。

## 4.0 预览版

在同一仓库继续下一项变更时，使用 [接续流程](commands/spine-goal.md#21-继续同一产品目标的下一项变更) 和 [数据库升级说明](../../docs/series.md)。模型负责实现，宿主确认变动，调度器逐版交付。首个接续需要全库升级，旧 CLI 不可继续写入。

## 3.2 持久目标

Claude Code、Codex、AGY 与保留的 Kimi 入口共享 [spine-goal 流程](commands/spine-goal.md)。在已安装的宿主内选择 `spine-goal`，已有目标提供 goal ID。宿主只负责收集输入、确认授权和查看证据。跨会话工作依赖运行中的 `npc daemon` 和同一个 SQLite 目标库。重启后用原仓库和原数据库续跑。

在项目根目录用 `npc router list` 核对执行端。创建目标、换端、交接和 daemon 恢复均按目标仓库读取 `.npc/v3-router.toml`。项目文件缺失时才读取 `~/.config/npc/v3-router.toml`，两者均缺失时使用内建值。项目和用户文件不会叠加。显式选择优先，其次采用已有目标授权、项目配置和系统默认值。选择执行端不受外层宿主影响。以下为项目 `.npc/v3-router.toml` 示例，场景由 OpenSpec delta 解析。验收命令须读取 Spine 传入的结构化输入，独立返回含证据的场景结果。

```toml
[goal]
generator = "ollama"
verifier = "deepseek"
daily_budget_usd = 2
total_budget_usd = 10

[changes.export]
oracle_cmd = "python3 judge.py"
protected_path = ["judge.py"]
write_scope = ["src/export"]
```

```bash
npc goal create --host codex --change export --request-id export-1 --preview
npc goal create --host codex --change export --request-id export-1 --expect-digest "$DIGEST"
```

预览返回 `digest` 和 `readiness`。配置能够被解析与实际服务已验证分开记录。检查提示的缺失能力，明确选择新执行端才可切换。项目配置不能默认授权软限额。CLI 计费若无法事前强制限额，创建时需在两条命令上都显式指定 `--budget-policy soft`。费用未知时按预留额记账。模型复审默认关闭。启用复审需异源的无工具服务。

| 执行端 | 绑定及使用方式 |
| --- | --- |
| Codex、Claude Code、AGY | `codex`、`claude`（别名 `cc`）、`agy`。各自使用原生非交互模式，固定模型和工作目录 |
| OpenCode、Qoder | `opencode` 配置 `model = "provider/model"`。另为 `qoder` 配置实际 `vendor` 和固定 `model`。自动分配不能证明上游独立 |
| Qwen Code、Kimi Code | `qwen-code` 和 `kimi-code` 调用客户端。直连服务是 `qwen` 和 `kimi` |
| ZCode | `zcode` 仅桌面交接。先用 `npc goal handoff --host agy export --goal-id "$GOAL_ID"` 取得隔离目录及命令。回传时使用同一交接的 `import --goal-id … --attempt-id … --handoff-id …`，放弃则用 `cancel`。勿公开交接令牌 |
| T3 Code | `t3code` 使用已有授权服务，需固定 `provider` 和 `model`。使用同一个 `T3CODE_HOME`，派发前要能读取项目线程列表。已派发后恢复同一线程，停止或失联时先核对已有改动和费用 |
| GPT 兼容 | `gpt` 使用 Chat Completions。配置 `base_url`、`api_key_env`、`model`、`vendor` 及真实每百万输入、输出价格。支持 `max_tokens_param = "max_completion_tokens"` 或 `"max_tokens"`，`temperature = "omit"`。仅文本服务设 `tool_mode = "text"`，供无工具规划或复审 |
| 兼容入口 | `dsh` 与 `aider` 须探测实际安装版本及配置。Aider 需要固定上游模型 |

内置配置可按需局部覆盖，例如在 `[profiles.t3code]` 中指定 `provider`、`model`、`reservation_usd`。新增相同协议的执行端可设置 `adapter = "cli"`、`cli_bin`、`cli_args`、`protocol`、`transport`（`stdin` 或 `argv`）、`vendor`、`model` 和价格或预留额。HTTP 价格字段为 `input_usd_per_1m`、`cached_input_usd_per_1m`、`output_usd_per_1m`。凭据仅引用环境变量名。实际接入与中断恢复须逐端验证，帮助输出和协议测试不会产生实测标记。

## 兼容原有运行流程

以下为 `spine-run` 等既有工作流的配置，持久目标使用上方独立流程。

## 三层职责

| 层 | 角色 | 由谁承担 |
|---|---|---|
| 智能层 | 调度 + 决策（排计划、spawn、读一行 JSON 分支） | 主 session（`/spine-run`） |
| 执行层 | 写代码 + 详细过程日志 + 一行 RESULT 回报 | `spine-coder` subagent |
| 底座 | 确定性机械动作（状态/事件/模板/子进程/指标） | `npc` CLI |

## 提供的能力

| 命令 / agent | 作用 |
|---|---|
| `/spine-run <目标 或 change名> [--auto]` | 主 harness：init→plan→（每个 change）implement→review→fix→archive→收尾。支持续跑。 |
| `spine-coder`（subagent） | 专职执行体，被 `/spine-run` spawn，产代码 commit + summary.md 详细日志。 |
| `/spine-spec "<目标>"` | 独立的 spec 生成入口：拆目标→撰写 openspec change→强制独立语义评审→固定轮次上限 fix 循环。不接管 `/spine-run` Step 2B；产出可被 `/spine-run <change名>` 直接消费。 |
| `spine-spec-writer`（subagent） | 专职 spec 生成执行体，被 `/spine-spec` spawn，只写 `openspec/changes/<id>/` 下的 artifact，不 commit。 |
| `/spine-analyze` | 读跨 run 指标，提 ≤3 条 harness 自迭代建议（只读不改，人审闸门）。 |

## 前置依赖

- **`npc` CLI**（必需，内置 `src/npc`）：
  在 agent-spine 仓库根 `uv tool install --force --from . npc`
- **`git`**、**`openspec`**（archive + 目标拆解需要）
- **`codex`**（默认 review 引擎；可经 `.npc/config.toml` 切 `claude` 引擎）

## 安装

```text
/plugin marketplace add cmzz/agent-spine
/plugin install agent-spine@agent-spine
```

随后在任意 git 工程内：

```text
/spine-run 给认证模块加限流 --auto      # 自由目标 → 自动拆解 → 全自主跑完
/spine-run add-rate-limit               # 已有 openspec change → 交互档跑
/spine-spec "给认证模块加限流"           # 只产 spec：撰写 + 强制语义评审，产出喂给 /spine-run
/spine-analyze                          # 跑几个 run 后分析、迭代 harness 自身
```

Codex 安装与调用：

```bash
codex plugin marketplace add /absolute/path/to/agent-spine
codex plugin add agent-spine@agent-spine
codex --add-dir "$HOME/.spine/worktrees" --add-dir "$HOME/task_log"
```

在 Codex 中调用 `$agent-spine:spine-run`、`$agent-spine:spine-spec`、`$agent-spine:spine-analyze`。Codex 负责 coding/spec writing 时，review 固定交给 Claude；Claude review 失败不会回退为 Codex 自审。

## 两种运行档

- **交互档**（默认）：plan 排好给你确认；review 卡死 / archive 失败时 AskUserQuestion 让你定。
- **auto 档**（`--auto`）：决策点交给 `npc auto-decide` 机械判定，fire-and-forget，只在真正卡死时才停。

## 全轨迹留存

所有 state / event / 每轮 review.json / 每个 summary.md 落 `~/task_log/<PROJ_KEY>/`，跨 run 指标落 `~/task_log/_telemetry/`，工程目录零侵入。`/spine-analyze` 据此持续优化 harness。

详见仓库根 [README](../../README.md) 与 [docs/usage.md](../../docs/usage.md)。
