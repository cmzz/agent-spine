## ADDED Requirements

### Requirement: summary-missing / commit-not-found 挂载可信观测面

`summary-missing` 与 `commit-not-found` 两根笼子的 `_CAGE_DEFS` 条目 SHALL 使用 `kind: "phase.exit"` + `filter_field: "outcome_reason"` + `filter_value` 分别为 `"summary-missing"` / `"commit-not-found"`，MUST NOT 继续使用 `kind: "auto_decide.decision"` + `trigger` 作为唯一观测面。该切换是**整条替换**（同一 `_CAGE_DEFS` 条目内直接改字段值），MUST NOT 同时保留新旧两个条目、MUST NOT 对同一次真实失败做并集或交集计数。原 `auto_decide.decision` 事件的 emit 逻辑不受本条目影响，仍照常落盘，仍可通过 `npc telemetry tail --kind auto_decide.decision` 单独查询。

#### Scenario: 计数与 phase.exit 真实失败数精确相等（非近似）

- **WHEN** 对同一份事件流、同一统计窗口（两条比对命令使用相同的 `--since` 取值），分别计算 (a) `npc telemetry cages` 对 `summary-missing`（或 `commit-not-found`）给出的计数（即 `cage_stats()` 结果），以及 (b) 该事件流该窗口内满足 `kind == "phase.exit"` 且 `outcome_reason == "summary-missing"`（或 `"commit-not-found"`）的事件条数
- **THEN** (a) 与 (b) MUST 精确相等（`==`）
- **AND** 该等式 MUST NOT 用"约"/"大致"/"量级相符"等不可判定措辞表达；具体数值（如历史数据集中的 18 次/4 次）MUST NOT 作为断言目标写入验收结果，只断言"二者相等"这一关系式恒成立

#### Scenario: 观察窗口内有真实触发时不得出现在删除候选

- **WHEN** 观察窗口内 `runs_observed >= min_runs_threshold`，且 `summary-missing`（或 `commit-not-found`）在新挂载的 `phase.exit` 观测面上的计数 > 0
- **THEN** 该笼子 MUST NOT 出现在 `npc telemetry cages` 输出的 `deletion_candidates` 中

#### Scenario: 同一笼子在真实零触发窗口内可以落入删除候选（本 change 论点关键）

- **WHEN** 观察窗口内 `runs_observed >= min_runs_threshold`，且 `summary-missing`（或 `commit-not-found`）在新挂载的 `phase.exit` 观测面上的计数为 0（即该窗口内对应真实故障确实一次都没发生）
- **THEN** 该笼子按 `cage_stats()`/`deletion_candidates` 既有语义正常参与判定，可以出现在 `deletion_candidates` 中
- **AND** 此为正确行为、不是缺陷或回归——本 change 修复的目标是让"零计数"这一信号本身重新变得可信（观测面已挂载到真实故障发生处），而不是让这两根笼子获得脱离真实计数的永久免删特权

#### Scenario: auto_decide.decision 事件仍可在被显式调用时产生并查询

- **WHEN** 外部编排、人工或其它调用方以 `--trigger summary-missing` 或 `--trigger commit-not-found` 显式调用 `npc auto-decide`（`plugins/agent-spine/commands/spine-run.md` 经 grep 核实：当前编排逻辑从未以这两个字面值调用该命令，本 change MUST NOT 新增此类调用点，不对编排层是否/何时调用作任何假设）
- **THEN** 对应的 `auto_decide.decision` 事件仍照常 emit
- **AND** 可用 `npc telemetry tail --kind auto_decide.decision` 单独查询该事件，不因本条目而消失或被覆盖

#### Scenario: 旧观测面上的事件不再贡献计数

- **WHEN** 事件流中存在 `kind="auto_decide.decision"` 且 `trigger="summary-missing"`（或 `"commit-not-found"`）的历史事件
- **THEN** `npc telemetry cages` 不再把该类事件计入 `summary-missing`/`commit-not-found` 的计数（计数仅来自新挂载的 `phase.exit` 观测面）

### Requirement: deletion_candidates 排除已知观测面系统性低估的笼子

`npc telemetry cages` 的 `deletion_candidates` 计算 SHALL 排除本 Requirement 穷举的四根笼子，即使其在当前映射的 `kind` 上计数为 0。该标注复用既有 `retained`/`retained_reason` 字段语义（人在回路裁决产物），MUST 携带持久的 `retained_reason` 说明零计数的真实根因，MUST NOT 只是裸布尔值。排除理由只有一类，MUST NOT 与普通"零计数即可信"笼子混为一谈：

- **B 类（观测面错配）**：`codex-failed` / `archive-failed` / `implementer-failed` / `fixer-failed` —— `spine-run.md` 确有真实字面调用（经 grep 核实分别为 2/2/3/4 处非零），但当前唯一观测面 `auto_decide.decision` 只能数到编排层无条件转发的这一部分，真实失败还大量发生在 `phase.exit`/`review.round` 等未被该笼子统计的面上（如 `archive-failed` 真实约 43 次触发只报 2），精确映射需要"一字段多值析取"或"两字段合取"才能挂载，属机制扩展，本 change 已裁决推后；本条排除标注不改变这四根笼子当前的 `kind`/`filter_field`

适用范围是以上四根笼子的穷举集合，不多不少。`stale` / `max-rounds` / `agent-timeout-exhausted` MUST NOT 归入本排除集合：`plugins/agent-spine/commands/spine-run.md` 第 703-712 行的 3d 决策表将 `stale`/`max-rounds` 列为合法触发场景，第 720 行的通用分派调用 `npc auto-decide --trigger <上表对应值>` 按表动态代入真实调用这两个值——literal grep（如 `grep -c -- "--trigger stale"`）对这种模板化调用点必然匹配不到，不能作为"从未被调用"的证据；真实 telemetry 计数进一步佐证：`stale` 实测 23 次（确凿非零触发），`max-rounds` 实测 0 次（真实未触发的可信信号，非观测缺失）。`agent-timeout-exhausted` 同理经 grep 核实存在 4 处真实字面 `--trigger agent-timeout-exhausted` 调用（编排层第 346/363/551/567 行）。三者当前唯一观测面 `auto_decide.decision` 均能捕获真实触发，不属于观测面错配；若其在某观察窗口内计数为 0，代表的是该触发场景在该窗口内确实未发生的真实信号，不是观测缺失，MUST 按既有语义参与 `deletion_candidates` 正常判定，不享受本 Requirement 的排除。

除上述四根笼子与既有 `verify-tests-rerun` 的既有裁决外，本 change MUST NOT 新增、移除或修改任何其它笼子的 `retained`/排除裁决。本 Requirement 不改变既有"保留低触发但守真实故障类的笼子"Requirement 的语义或 `verify-tests-rerun` 的既有裁决，是对同一 `retained` 排除机制的应用范围扩展。

#### Scenario: 已知需要机制扩展才能精确映射的笼子不因零计数进入删除候选

- **WHEN** 同一观察窗口内 `runs_observed >= min_runs_threshold`，且 `codex-failed`/`archive-failed`/`implementer-failed`/`fixer-failed` 在其当前 `auto_decide.decision` 观测面上的计数均为 0
- **THEN** 它们仍标注 `retained`，出现在输出的 `untriggered` 与 `retained` 列表中，且 MUST NOT 出现在 `deletion_candidates` 中，直到后续 change 完成精确映射并显式移除该标注

#### Scenario: 有真实动态调用路径的笼子按真实计数正常判定，不享受本 Requirement 排除

- **WHEN** `stale`/`max-rounds`/`agent-timeout-exhausted` 在 `runs_observed ≥ min_runs_threshold` 的观察窗口内于其当前 `auto_decide.decision` 观测面上计数为 0
- **THEN** `npc telemetry cages` MUST NOT 为它们加 `retained` 标注、MUST NOT 因本 Requirement 而将其排除出 `deletion_candidates`
- **AND** 它们是否出现在 `deletion_candidates` 完全由 `cage_stats()` 既有语义（真实计数）决定，与本 Requirement 无关
