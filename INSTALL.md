# 安装 Agent Spine 4.2.2

Spine 包含命令行工具 `npc` 和可选的宿主插件。所有宿主共用同一个 CLI。

## 首次安装

准备 Git、uv 和 Python 3.11 或更高版本。从当前检出的仓库构建 Python 包 `npc`。

```sh
git clone https://github.com/cmzz/agent-spine.git
cd agent-spine
uv tool install --from . npc
npc --version
npc doctor
```

本发行版应显示 `npc 4.2.2`。安装前可核对 `pyproject.toml` 中的版本。开发环境可在仓库内使用 `uv sync --locked` 和 `uv run npc --version`，无需覆盖当前用户的工具。

若命令不可见，用 `uv tool dir --bin` 查看可执行目录。可运行 `uv tool update-shell` 后重新打开终端。用 `command -v npc` 确认当前命令的来源。根据 `npc doctor` 的结果补齐实际工作流依赖。涉及规格生成、验证或归档时需要 OpenSpec CLI。生成和模型复审分别依赖对应执行端，必须遵守项目的预算和独立性配置。

## 安装所用宿主

以下命令从同一版本的仓库根目录执行。重启宿主后，在技能或命令清单中确认 `spine-goal` 可见。

### Claude Code

```sh
claude plugin marketplace add "$(pwd)"
claude plugin install agent-spine@agent-spine --scope user
claude plugin list
```

通过 `/spine-goal` 操作持久目标。已安装插件时使用 `claude plugin update agent-spine@agent-spine`。

### Codex

```sh
codex plugin marketplace add "$(pwd)"
codex plugin add agent-spine@agent-spine
```

在会话中使用 `$agent-spine:spine-goal`。若工作树或状态目录无法写入，在宿主中仅授予所需目录权限。

### Antigravity

从相同来源生成只包含目标技能的独立插件。保留已安装插件引用的目录。

```sh
bundle=$(mktemp -d)
python3 scripts/build_goal_plugin.py --out "$bundle"
agy plugin validate "$bundle" --strict --json
agy plugin install "$bundle"
```

### Kimi Code

在宿主中用 `/plugins` 管理本地插件，选择仓库里的 `plugins/agent-spine`。检查宿主实际加载的版本和工作目录授权。原有工作流说明见[使用指南](docs/usage.md)。

## 安装后检查

在目标 Git 仓库内运行下列命令。这组检查无需启动业务目标。

```sh
npc router list
npc goal create --help
npc learn status --repo .
npc collaboration capabilities --worker local-probe
```

查看[目标操作](plugins/agent-spine/commands/spine-goal.md)了解如何预览和批准一次交付。创建目标后还需启动守护进程。学习默认关闭，启用后初始试验额度为零。安装不会启动付费后台进程。

## 更新与回退

1. 升级旧目标库前先停旧守护进程，核清在途调用、审批和费用。对 SQLite 目标库作一致性备份，保留对应 Git 提交、分支及验收程序。
2. 在已更新的仓库根目录运行 `uv tool install --force --from . npc`。按上文更新插件，并核对各宿主使用同一版 CLI。
3. 原 3.2 库在首次成功确认版本接续时升级到 40，影响库内所有目标。仅预览不会执行此升级。详见[接续和回退说明](docs/series.md)。
4. 如需回退，先在相关项目中运行 `npc learn stop --repo .`，停止学习和守护进程，核对未结项。按旧版源码重新安装 CLI 与插件。仅用旧版程序打开独立恢复的旧库副本，保留新版记录以核对差额和已派发的动作。

## 卸载

停止相关进程后运行 `uv tool uninstall npc`，再通过各宿主的插件管理入口移除插件。保留工作树与目标库，直至确认没有待恢复任务。
