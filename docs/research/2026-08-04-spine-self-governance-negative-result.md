# spine 自治理闸门：否定性结论

**日期**：2026-08-04
**状态**：结论已定，路线放弃。两条 change 未实施、不归档。
**证据**：`spine/2026-08-03-1856-14168710` 分支上的 `ef8ee12` / `3a465ad` / `6b1c429` 三个提交，含 12 轮独立语义评审记录。

---

## 起因

研究 [qwen-code-dev-bot/oh-my-cli](https://github.com/qwen-code-dev-bot/oh-my-cli) 的自治研发机制后，判断其 **protected-paths 治理平面**最值得移植到 spine：spine 本身就是一个会改自己的 harness（`/spine-run` 跑的 change 目标就是 `src/npc/`），当时没有任何机制阻止「同一次自动流程既改门禁又过门禁」。

git 历史证实这不是假想风险，已实际发生过一次：

```
5653fe9  feat(review): round≥2 delta-review 分类与硬收敛判定   ← 改 review 引擎本身
24dce1a  fix(review-delta-convergence): review round 1 ...
451e131  fix(review-delta-convergence): review round 2 ...
cb75c0f  fix(review-delta-convergence): review round 3 ...
62e3973  chore: archive review-delta-convergence               ← 通过了被它自己改过的闸门
d92ff08  Revert "chore: archive review-delta-convergence"
134820a  Revert "feat(review): round≥2 delta-review ..."       ← 全量回滚
```

## 试过的两条路线，及各自的死因

### 路线一：仓库内枚举受保护函数（`harness-self-modification-guards`）

在 `src/npc/` 内实现 `check_governance`，枚举受保护路径与函数，diff 命中则要求 `npc archive run --governance-ack`。

**8 轮评审，blocking 轨迹 8→7→7→4→6→4→3→4，在 3-7 区间震荡不收敛。** 六轮出现同型 finding：

| 轮次 | finding |
|---|---|
| r0 | 保护路径遗漏 ack 的生成与传递调用链 |
| r1 | 官方自动归档编排文件未纳入治理路径 |
| r2 | 治理基线的写入与重置代码未被治理路径保护 |
| r3 | 产生安全判定输入的辅助函数不在治理保护范围内 |
| r5 | 新增 untracked 路径辅助函数未纳入保护清单 |
| r7 | 未覆盖通过替换 CLI dispatch 绕过受保护调用链的路径 |

受保护函数清单从 3 个涨到 13 个仍未闭合。

**死因 —— 无穷回归**：执行检查的代码与被检查的代码同处一个仓库，**每一道守卫都需要一道守卫**。r3 的 critical 已直指根因：「门禁由被检查的代码自身执行，无法形成自修改信任根」。

### 路线二：仓库外信任根（`governance-external-trust-root`）

取消函数清单，改由仓库外的**非 editable npc 安装快照**执行判定。已核验的事实：

```
readlink -f ~/.local/bin/npc
  → ~/.local/share/uv/tools/npc/bin/npc
direct_url.json
  → {"url":"file:///Users/ethan/Workspace/agent-spine","dir_info":{}}    ← 无 editable:true
pyproject.toml
  → [tool.hatch.build.targets.wheel]  packages = ["src/npc"]
```

即安装副本是快照拷贝，worktree 内改 `src/npc/` 影响不了执行判定的进程。规模确实小了一半（768 行 vs 1651 行），round 0 的 blocking 也从 8 降到 4，同型回归 finding 消失。

但 **4→3→3→5**，round 3 反弹并出两条 critical，最深的一条是：

> **指纹漂移无法保证在下一次 archive 捕获静默提升**

信任根指纹在每个 change 的 `add_change` 时采集基线。因此「改门禁 → 旧快照下归档 → 重装提升 → 下一个 change 采集到的基线就是新快照」——漂移检测只在**单个 change 生命周期内**有效，跨 change 即失效。

**死因 —— 基线可被重新基线化**：`state.json`、包内 manifest、信任根指纹，**spine 的每一个候选基线都是 spine 自己写的**，因此都能被「提升」这个动作本身覆写。这条路上没有不动点。

## 为什么 oh-my-cli 没有这个问题

一开始的理解「因为强制层在仓库外」不够准确。真正的原因是：

**强制层由另一个当事方运营，用的是那一方自己的状态。**

GitHub 的服务器持有 PR author 身份、CODEOWNERS 审批记录、workflow 运行结果。bot 写不了那些状态——它连读都只能通过 API 读。三层强制（prompt 禁止 / CODEOWNERS / CI 检查 PR author）里只有后两层可信，而这两层都不执行 bot 的任何代码。

spine 是单机单人，**没有第二个当事方**。这不是实现难度问题，是拓扑问题。

## 结论

**单机 spine 建不出防蓄意绕过的自治理闸门。**

推论：任何声称「能防住蓄意绕过」的 spine 自治理 spec，评审都能持续找到新的绕法，永远找得到——因为那个承诺兑现不了。12 轮评审里绝大多数 blocking 都是同一句话的变体：**「有权限的人可以绕过」**。

## 若将来重启，唯二可行的方向

1. **降威胁模型**（成本低）：明确写死「闸门防的是自动流程的意外闭环（`--auto` 一路跑下去顺手改了门禁又自己盖章），**不防**拥有 shell 的人蓄意洗白；人是锚点不是攻击者」。与 `docs/principles.md` 不变量 3 的定位前提一致。此时 manifest / 指纹 / 重装检测 / 自举分支全部不需要，只留：治理路径前缀清单 + `npc archive run --governance-ack` + `--auto` 档中止并落可观察状态。规模约为路线二的三分之一。
2. **引入第二当事方**（成本高）：把强制层搬到 remote 的 CI 上，真正复刻 oh-my-cli。有真闭包，代价是要建 CI、要处理离线开发。

## 同期产出的可执行发现（与本线无关，仍然有效）

调查过程中跑的跨 run 日志分析（`npc telemetry agg --by week`，5543 事件 / 378 run）留下三个有数据支撑的待办，见
`docs/optimization-proposals/` 与下方摘要：

1. **`npc telemetry cages` 的观测路径有偏**：9 根笼子定义为 `kind: "auto_decide.decision"`（`src/npc/telemetry.py::_CAGE_DEFS`），只统计 `--auto` 路径。该 kind 跨 378 run 仅约 59 条事件（同期 `phase.exit` 有 1517 条）。后果：`summary-missing` 实际触发 12 次、`commit-not-found` 实际触发 3 次（见周聚合 `reasons` 字段），但 `cages` 报告 0 并把它们列入 `deletion_candidates`。**决定「该松哪根绑带」的仪表本身给出假读数**，是后续所有松绑动作的前置。
2. **review 轮次不收敛**：`review-r0` 到 `review-r4` 的 changes-requested 比例为 88% → 89%，几乎不随轮次下降。这是最大成本中心（约 1090 次 review 轮 × p50 约 5 分钟）。建议把默认 `max_rounds` 降到 2 做 A/B，观测归档后 revert 率与 `rerun-tests-failed` 是否变化。
3. **`category_recurrence_after_sweep_claim` 跨 6 周触发 1101 次**（W30 单周 471）。「让 coder 自报已清扫某类别」这个机制本身不工作，考虑拆除自报要求而非继续加码监管。

另附：`spec_attributable_blocking_rate` 从 W28 的 0.13 单调涨到 W32 的 0.43——越来越多的代码 review blocking 归因到 spec 层，重心应前移到 spec 质量，而不是在后面加更多 code review 轮次。
