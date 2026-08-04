## Context

`npc telemetry`（近 14 天：3114 事件 / 269 change / 1013 小时 phase 时间）显示中位数 change 健康（0.6h/4 轮），但前 3 个 change 吃掉 312 小时（31%），最长 109.7 小时只跑了 4 轮。成因是单 phase 墙钟失控（implement p50=2565s / p95=14303s），不是轮数。既有 `src/npc/agent.py::timeout_budget()`/`record_timeout()`（base 1800s × 1.2^n、上限 3600s、最多 5 次超时后 exhausted）只管**单次 agent 调用**级别的重派预算，不管**跨 phase 累计**——一个 change 即使每次单独调用都在预算内、被反复重派 5 次，累计墙钟仍可能失控到 100+ 小时，且这个累计值在运行过程中对人不可见，只能靠 telemetry 事后聚合发现。

`progress[seq-1].phases` 字典已经是每个 change 每个已完成/进行中 phase 的 `duration_ms` 权威落点（`src/npc/pipeline.py::_do_phase_enter`/`_do_phase_exit`）；对它求和的逻辑已经独立实现了两处（`state.py::_total_duration_ms` 供 state.md 渲染、`spec_report.py::_total_duration_ms` 供收尾报告），但两处都是**事后展示**，不是运行中的**门禁**。本 change 需要的是第三个用途：运行中、在决定是否进入下一个 phase 之前，读一次累计值并与预算比较——这是一个新的调用时机，不是又一次重新发明求和逻辑。

同一批数据里，`category_recurrence_after_sweep_claim`（fixer 自报某 category 已扫完、下一轮又复现的检测）近 14 天触发 856 次、跨 6 周 1101 次——复发率高到证明"自报已扫完"这个信号本身不可信，继续监管一个不可信信号只是给噪音加码，不产生真实防护价值，应当拆除。它与"连续 streak 强制穷举"（`category_streaks`）共享同一个 spec 文件（`openspec/specs/coder-category-streak-sweep/spec.md`）但是两套独立机制：前者判定"自报之后有没有复现"，后者判定"同一 category 连续出现几轮"——本 change 只拆前者。

## Goals / Non-Goals

**Goals：**

- 新增 per-change 累计墙钟预算查询命令 `npc phase budget-check --seq N --phase <name>`，累计口径复用 `progress[seq-1].phases` 现存 `duration_ms` 字段求和，不新建计时持久化落点。
- 预算超限时：允许当前正在执行的 phase 跑完，下一个 phase MUST NOT 开始；`--auto` 档落 `skipped-auto`，交互档直接落 `needs-user-decision`（不经 `AskUserQuestion`）；两档均排除在跨 change 系统性阻塞检测之外。门禁覆盖**每一个** phase-start 事件（implement / review-r0 / 每轮 fix / 每轮 review / archive / force-archive 重试），不留空隙（见 D4，修复 F1）。
- 门禁查询本身失败时（state 不可读、`--seq` 越界、预算配置加载失败、返回体缺字段或字段类型非法、**应计且已结束 phase 的 `duration_ms` 缺失/非数值/为负**）MUST fail-closed：不得放行下一 phase，且落盘与"真实超限"可区分的原因，不得误报为预算超限（见 D9，修复 F2；round-2 spec-fix 补充 duration_ms 异常一类，修复 F3）。查询失败是基础设施性异常，MUST 正常参与跨 change 系统性阻塞检测（连续触发可整体中止），与"预算确已超限"MUST 排除在系统性检测外的既有约定互不冲突（见 D9，round-2 spec-fix 明确该差异不是矛盾）。
- 预算耗尽必须可观察：新增独立 telemetry 事件 + 复用 `auto_decide.decision` 事件；`state` 中可查（`progress[seq-1].reason` 携带 `budget-exhausted-*` 字符串；查询失败携带 `budget-check-query-failed-*` 字符串）。
- 默认 8 小时，`[coder]` 节 TOML 可配置，不新增 CLI 参数，不写入 `openspec/project.md`。
- 拆除 `category_recurrence_after_sweep_claim` 自报监管链路（复现检测计算、fix prompt 复现文案、review phase-exit 差集 emit、spec-report 的 `unsubstantiated` verdict），保留 `categories_scanned` 字段本身与 `category_streaks` 机制。

**Non-Goals：**（详见 proposal.md「Non-Goals」，此处不重复列出理由）

- 不覆盖 spec 侧四个 phase。
- 不掐断正在运行的 phase，不与单次 agent `timeout-budget` 机制耦合。
- 不新增 CLI 参数。
- 不调 `max_rounds`/`max_rounds_large`，不碰 `verify-tests-rerun`。
- 不一并拆除 `categories_scanned` 字段与 `category_streaks` 机制。

## 不变量 3 自问（MUST 显式论证）

> 加任何新硬轨前先问："**这是因为去掉人了吗？**" 不是，就别加。——`docs/principles.md` 不变量 3

**本次答案：不是。** spine 仍然是人驾驭的 skill，人（编排者 + 用户）随时可以打断、查看 `npc status`、手动 `Ctrl-C`。加这根硬轨的理由不是"要把 spine 变成无人值守系统所以需要更多机器闸门"，而是一个更朴素的可观察性缺口：**今天没有任何机制在一个 change 跑到 109.7 小时时喊停，而人在长时运行（尤其是 `--auto` 档 fire-and-forget、或交互档但人没有全程盯屏）中也看不见这个累计值**——`npc telemetry` 是事后聚合工具，要等到一次 run 彻底结束、或者人主动去跑它，才会暴露"这个 change 已经吃掉一整天"这件事；在 run 进行中，`state.md` 只逐 phase 展示、不做跨 phase 累计门禁判断，人没有一个"该收手了"的确定性信号。

这与不变量 3 的"笼子最小化"并不矛盾：本 change 不是给系统加一层新的自主决策能力（不判断"要不要继续"，只判断"是否该把决定权交还给人"），且严格通过 D-2 的裁决把复杂度压到最低——不联动既有 timeout-budget、不引入新持久化字段、只在既有数据（`progress[seq-1].phases`）上加一次运行中的读取+比较。这正是"用最简单的确定性门达成目标"的笼子最小化实践，而不是照搬 aidevos 式的重机器。

## Pattern Mapping

> 本段落原样带入 `pattern-interrogation.md` 的 `## Open Questions` 与 `## User Decisions (Interactive)`（该文件含 `## User Decisions (Interactive)` 标题，按契约取该分支）。

### Open Questions

- 累计墙钟预算是否需要覆盖 spec 生成/评审侧的 4 个 phase（`spec_interrogate`/`spec_write`/`spec_fix-rN`/`spec_review-rN`）？这些 phase 的计时落在与 `STATE_JSON.progress` 完全解耦的独立文件（`run_dir/spec-<change_id>/timeout_state.json` 记的是 retries 不是 duration_ms，实际 duration 只以 telemetry `spec_review.round` 的 `duration_ms` 字段一次性 emit、未持久化累计值）。若要覆盖，需要新的持久化落点；若不覆盖，需在 design 与 spec 中显式声明为 Non-Goal 并说明理由（用户原始诉求的动机数据里 "spec_review 92.2h/37.4h" 已被单独列出，暗示可能是想覆盖，需要用户确认）。
- 8 小时默认预算超限后的收敛目标是"当前正在跑的这个 phase 允许跑完，下一个 phase 不再开始"，还是"一旦确认超限就应该立即中止当前正在执行的 phase"（例如通过 timeout 机制提前掐断一个正在运行中、预计会跑很久的 implement/fix）？如果是后者，需要与既有单次 agent timeout-budget 机制产生联动（例如把剩余累计预算作为本次 spawn 的 timeout 上限的额外约束项），这比"phase 之间的门禁"复杂得多，需要用户明确取舍。
- `--auto` 档下 budget-exhausted 复用 `skipped-auto` 语义（同 `agent-timeout-exhausted`）；交互档下用户诉求提到"同样 MUST 停，不得自动放行"，这是否意味着交互档也不再 `AskUserQuestion`、而是直接落 `needs-user-decision` 等人工介入（与 `--auto` 档表现一致，只是 auto 档额外经 `npc auto-decide --apply` 自动落 `skipped-auto`，交互档停在 `needs-user-decision` 等人工在 Step 3d 处理）？需要用户确认两档在 budget-exhausted 上的行为差异边界。
- `budget-exhausted` 触发后是否应该像 `merge-evicted`/`archive-failed` 一样有专属的 `_decide` 分支保护（排除在跨 change 系统性阻塞检测 `_is_systemic_block` 之外），还是应该正常参与系统性检测（即连续 3 个 change 都因 budget-exhausted 被 skip，会触发全局 abort）？8 小时预算是一个**新的、可能高频触发的**软阈值，若不排除在系统性检测外，可能导致"每个大 change 都被判定 budget-exhausted → 3 个之后全局 abort"这种过度收敛，需要用户确认期望行为。
- 默认预算 8 小时是否需要项目级 TOML 可配置（`[coder]` 或新 section），配置项命名与既有 `coder.phase` 风格如何对齐？（类比 `coder-category-streak-sweep` 的阈值配置放在 `[coder]` 节且不新增 CLI 参数、不写入 `openspec/project.md` 的先例）
- `categories_scanned` 字段与 `category_streaks`（连续 streak 强制穷举）机制被判定不在本次拆除范围——是否需要用户显式确认这一切割边界，还是本 change 应该把它们一并写入 proposal 的 Non-Goals 段以避免歧义？

### User Decisions (Interactive)

#### D-1 — 不覆盖 spec 侧四个 phase

**裁决：累计预算只覆盖 implement / fix-rN / review-rN / archive，spec 侧（`spec_interrogate` / `spec_write` / `spec_fix-rN` / `spec_review-rN`）显式列为 Non-Goal。**

理由：近 14 天 1013 小时里 spec_review 仅 37.4 小时（3.7%），且 `spec_interrogate` / `spec_write` / `spec_fix` 连 top 榜都进不去；而长尾（109.7h / 109.6h / 92.7h 三个 change）全部来自 implement + fix。覆盖 spec 侧需要新建持久化落点（其计时目前只以 telemetry `spec_review.round` 的 `duration_ms` 一次性 emit、不落累计值，且与 `STATE_JSON.progress` 完全解耦），为 3.7% 的成本新增一套记账是不划算的范围扩张。

我在动机数据里列出 spec_review 是为了给出完整时间分布，**不是**暗示要覆盖它。proposal MUST 在 Non-Goals 写明此点与理由。

#### D-2 — 收敛点是「phase 之间的门禁」，不掐断正在跑的 phase

**裁决：预算超限时，允许当前正在执行的 phase 跑完，但下一个 phase MUST NOT 开始。**

MUST NOT 与既有单次 agent `timeout-budget` 机制联动、MUST NOT 把剩余累计预算折算成本次 spawn 的 timeout 上限。理由：那样做需要在两个层级的预算之间建立耦合，复杂度远高于收益；而按不变量 3「笼子最小化」，能用最简单的确定性门达成目标就不该上复杂机制。

代价必须显式写清楚：最坏情况为「预算耗尽点 + 一个完整 phase」。以 implement p95 = 14303s（4 小时）计，8 小时预算的最坏墙钟约 12-13 小时。相对于现状 109.7 小时，这个近似度足够；design.md MUST 把该最坏值与「为什么接受」写成 Open Risk，MUST NOT 隐去。

#### D-3 — 两档都停，只是落点不同

**裁决：`--auto` 与交互档在 budget-exhausted 上**行为一致：都停，都不自动继续、不自动 archive。

- `--auto` 档：经 `npc auto-decide` 落 `skipped-auto`（复用 `agent-timeout-exhausted` 的既有语义）
- 交互档：直接落 `needs-user-decision` 等人工介入，**MUST NOT** 用 `AskUserQuestion` 询问"要不要再给点预算"然后自动续跑

理由：预算的意义就是强制人重新评估。若交互档能一路点"继续"，预算退化成一个提示框，长尾照跑不误。

#### D-4 — budget-exhausted 排除在系统性阻塞检测之外

**裁决：`budget-exhausted` MUST 像 `merge-evicted` / `archive-failed` 一样有专属 `_decide` 分支，排除在 `_is_systemic_block` 的跨 change 统计之外。**

理由：预算耗尽是**设计内的软阈值命中**，不是故障信号。若参与系统性检测，连续 3 个大 change 命中预算就会触发全局 abort——把一个正常的"该请人看一眼了"升级成"整条流水线停摆"，是过度收敛。

#### D-5 — 默认 8 小时，项目级 TOML 可配

**裁决：默认 8 小时；MUST 可通过项目级 TOML 配置；MUST NOT 新增 CLI 参数、MUST NOT 写入 `openspec/project.md`。**

命名与放置对齐 `coder-category-streak-sweep` 的既有先例（阈值配置进既有 section、不新增 CLI 面）。具体 section 与键名由 write 轮按仓库现有风格决定，但须在 design 记录选择理由。

配置值 MUST 经既有 `config.py` 的校验范式（类型 + 下界）校验，非法值 fail-closed 报 ConfigError，不静默回落默认值。

#### D-6 — 拆除边界只到自报机制本身，其余显式列 Non-Goal

**裁决：本 change 只拆除 `category_recurrence_after_sweep_claim` 自报要求及其配套监管（含相关 prompt 契约与 telemetry 事件）。`categories_scanned` 字段与 `category_streaks`（连续 streak 强制穷举）机制 MUST NOT 一并拆除，MUST 写入 proposal 的 Non-Goals 段以消除歧义。**

理由：拆前者有数据支撑（近 14 天触发 856 次、跨 6 周 1101 次，如此高的复发率证明"自报已清扫"这个信号本身不可信，监管它等于给噪音加码）；后两者**没有任何成本数据**，按不变量 3「硬轨应被真实方差打出来」，没被数据打中的就不动。

### Analog 沿用/偏离说明

- **Analog A（`agent.py` 单次超时预算）**：沿用其"调用前查预算→超限则转 auto-decide 决策点，不再继续"的触发点形状与 caller 侧判空/异常处理模式（exit code + `.ok` + 字段类型校验，任一失败保守停止）；**偏离**在于本 change 是跨 phase 累计聚合，不是单次调用退避，二者不共享同一计数字段，也不互相调用（D-2）。
- **Analog B/C（phase 计时落点 + 两处既有求和实现）**：直接复用 `progress[seq-1].phases` 作为唯一数据源，不新增记账写入点；求和逻辑对齐既有实现但作为**第三个消费方**新增一次调用（运行中门禁），不是第三次重新发明同一段代码（见 Decision D2）。
- **Analog D（auto-decide 触发器范式）**：`budget-exhausted` 分支形态直接照抄 `merge-evicted`（前置于系统性检测、终态 skip、不重试）而非 `agent-timeout-exhausted`（后者仍在系统性检测范围内）——因为 D-4 明确要求排除在系统性检测外，`merge-evicted` 的代码位置（系统性检测判断**之前**直接 return）恰好是这个语义的现成实现范式。
- **Analog E（needs-user-decision 收敛范式）**：交互档直接复用 `progress[seq-1].status = "needs-user-decision"` 这一既有状态值与既有"检查到 needs-user-decision 立即进 3d、不继续"控制流分叉，不新增状态值，只新增 reason 字符串前缀 `budget-exhausted-`。
- **Analog F（待拆除机制的精确边界）**：`category_streaks`（含其共享的 `_review_rounds_ordered` 辅助函数）与 `categories_scanned` 字段本身完全保留；只拆 `recurred_categories`/`recurred_category_names`/`_fix_scanned_ordered`/`_parse_scanned_csv` 及其全部消费链路（见 Decision D8）。

## Decisions

### D1 — 配置：`[coder].wall_clock_budget_hours`，默认 8.0，`CoderConfig` 新字段

对齐 `CoderConfig.category_streak_threshold`（同样是 `[coder]` 顶层键、无 CLI 覆盖、`__post_init__` 校验非法值 fail-closed）的既有先例：

```python
# CoderConfig（src/npc/config.py）新增字段
wall_clock_budget_hours: float = 8.0

# __post_init__ 新增校验（同 category_streak_threshold 校验范式）：
if (
    not isinstance(self.wall_clock_budget_hours, (int, float))
    or isinstance(self.wall_clock_budget_hours, bool)
    or self.wall_clock_budget_hours <= 0
):
    raise ConfigError(
        f"[coder].wall_clock_budget_hours 必须是正数，得到："
        f"{self.wall_clock_budget_hours!r}"
    )
```

TOML 加载函数（`load_config` 内 `coder_raw` 解析块）新增 `wall_clock_budget_hours_raw = coder_raw.get("wall_clock_budget_hours", 8.0)`，同一 dataclass 校验入口生效，不单独重复校验逻辑。

取小时而非毫秒作为配置单位：与用户诉求原文"默认 8 小时"直接对应，避免配置文件里出现一个不直观的毫秒大数；换算到 `budget_ms = int(wall_clock_budget_hours * 3600 * 1000)` 只在查询命令内部发生一次。

备选：新增独立 `[budget]` 顶层 section。放弃，因为 D-5 明确要求对齐 `coder-category-streak-sweep` 的既有先例（阈值配置进 `[coder]` 既有 section），且预算概念本质上是"coder 执行多久算过量"，与 `category_streak_threshold` 同属"coder 该收敛了"这一类阈值，归入同一 section 认知负担更低。

### D2 — 累计口径：复用 `state.py::_total_duration_ms`，提升为公开 `total_duration_ms`

`state.py::_total_duration_ms(phases)`（204-212 行）与 `spec_report.py::_total_duration_ms(entry)`（93-102 行）逻辑逐字同构，均已是"对某 change 的 phases 求和"的既有实现（Analog C）。本 change 新增的 budget-check 是第三个消费方，**不第三次重新实现**同一段代码：

- `state.py::_total_duration_ms` 去掉前导下划线、提升为模块公开 API `total_duration_ms(phases: dict) -> int | None`（签名与行为完全不变，仅可见性变化）；`state.py` 内部唯一调用点（282 行，`render_state_md`）同步改名。
- 新增的 budget-check 逻辑（见 D3）从 `state` 模块 import 并调用 `_state.total_duration_ms(phases)`——但**仅在 budget-check 自身完成范围过滤与合法性校验之后**（round-2 spec-fix 新增前置步骤，修复 F3）：`total_duration_ms` 本身不做四类 phase 范围过滤，也不校验负数（只对非 `None` 的 `duration_ms` 做 `int(d)` 求和，`d` 为非法字符串时会抛异常向上传播、天然 fail-closed；但 `d` 为负数时会被正常累加，不会被拒绝），这是它服务 `state.md` 展示场景时的既有、合理行为（展示一个可能异常的负值好过直接崩渲染）。budget-check 场景语义不同——负值或范围外 key 若被静默接受，会低估累计值、可能错误放行超限 change，属于安全门，因此 budget-check MUST NOT 直接把 `total_duration_ms` 的宽松产出当作最终判定输入，MUST 先做 D3 描述的范围过滤 + 合法性校验，再把过滤后的 phases 子集传给 `total_duration_ms` 求和。
- `state.py::total_duration_ms` 函数本身**不改**（不新增范围过滤或负数校验形参，保持 `state.md` 展示场景的既有宽松行为不变）——避免为了 budget-check 一个消费方的更严格需求而改变一个被 `state.md` 渲染路径依赖的既有函数的宽松语义，那是与本 change 目标无关的行为变更，出了范围就不做；严格校验完全封装在 budget-check 自身的调用前置逻辑里（D3）。
- `spec_report.py::_total_duration_ms` **保持不变，不做去重重构**——它服务的是收尾报告场景（事后展示），与运行中门禁是不同调用时机、不同调用方，本 change 的范围纪律（"MUST 保持小"）不要求顺手重构一个已经在正常工作、只是巧合同构的既有函数；把它也改成从 `state` 模块 import 属于与本 change 目标无关的清理性重构，出了范围就不做。

### D3 — 新增查询命令 `npc phase budget-check --seq N --phase <name>`

放在 `src/npc/events.py`（与 `phase enter`/`phase exit` 同源模块，复用其 `VALID_PHASE_RE`/`_validate_phase` 校验 `--phase` 取值为 `implement|archive|review-rN|fix-rN` 之一——这一约束天然把 D-1 的"只覆盖这四类 phase"编码进类型系统，spec 侧 phase 名字不满足该正则，传入即报错，不会被误用去查询 spec 侧累计值）：

```python
# round-2 spec-fix：新增范围过滤 + 合法性校验，修复 F3（去掉原 `or 0` 的静默低估路径）
_IN_SCOPE_PHASE_RE = VALID_PHASE_RE  # 复用 D3 既有引用的同一份正则，implement|archive|review-r\d+|fix-r\d+


class BudgetCheckDataError(Exception):
    """应计且已结束 phase 的 duration_ms 缺失/非法/为负——与 ConfigError/state_not_found/
    seq_out_of_range 同属 D9 fail-closed 校验覆盖的异常类，未被单独 catch，正常向上传播、
    exit code 非 0，调用方（spine-run.md，D4/D9）据此判定为查询失败。"""


def _scoped_valid_phases(phases: dict) -> dict:
    """按 D1 范围过滤（只保留四类 phase 键，其余静默丢弃，不报错，修复 F3 的"范围外
    key 不计入"要求）；对保留下来的每个已结束 phase 校验 duration_ms 合法性（非 None
    则必须是非 bool 的 int/float 且 >= 0，否则 fail-closed 抛错，修复 F3 的"负数/非
    数值不得被当 0 吞掉"要求）。"""
    scoped = {k: v for k, v in phases.items() if _IN_SCOPE_PHASE_RE.match(k)}
    for k, v in scoped.items():
        entry = v or {}
        d = entry.get("duration_ms")
        status_done = entry.get("status") == "done"
        if d is None:
            if status_done:
                raise BudgetCheckDataError(
                    f"phase {k!r} 已标记完成但缺少 duration_ms"
                )
            continue  # 未完成 phase 允许没有 duration_ms（正常在途状态）
        if isinstance(d, bool) or not isinstance(d, (int, float)) or d < 0:
            raise BudgetCheckDataError(
                f"phase {k!r} 的 duration_ms 非法：{d!r}"
            )
    return scoped


def budget_check(args: argparse.Namespace) -> None:
    """``npc phase budget-check --seq N --phase <name>``。

    纯查询；不修改 state。累计口径 = progress[seq-1].phases 中范围内四类 phase 现存
    duration_ms 求和（先经 `_scoped_valid_phases` 过滤+校验，再复用 state.total_duration_ms
    对已验证子集求和，design D2/D3）。--phase 仅用于携带"即将进入哪个 phase"这一上下文
    信息（写入 reason 字符串与 telemetry 事件），不参与累计值计算本身——累计值恒为该
    change 迄今为止全部已落盘、范围内、已验证 phase 的总和，与即将进入哪个 phase 无关。
    """
    _validate_phase(args.phase)
    p = _paths.load_paths(args)
    state = _state.read_state(p.state_json)
    entry = state["progress"][args.seq - 1]
    phases = entry.get("phases") or {}
    scoped = _scoped_valid_phases(phases)  # 未捕获异常向上传播 → fail-closed（D9）
    # 校验通过后，scoped 内全部 duration_ms 均合法；total_duration_ms 返回 None 仅代表
    # "范围内暂无任何已结束 phase"（例如 implement 尚未开始时的首次查询），是合法初始态，
    # 不是异常，此处折算为 0 不构成 F3 指出的"静默低估"（低估需要先有一个非法/缺失值被
    # 吞掉，而这里根本不存在任何范围内条目）。
    cumulative_ms = _state.total_duration_ms(scoped) or 0
    cfg = load_config(p.repo_root)
    budget_ms = int(cfg.coder.wall_clock_budget_hours * 3600 * 1000)
    exceeded = cumulative_ms >= budget_ms
    if exceeded:
        _telemetry.emit_budget_exceeded(
            proj_key=p.proj_key, canonical_proj_key=p.canonical_proj_key,
            run_ts=p.run_ts, change_seq=args.seq, change_id=entry["change_id"],
            phase=args.phase, cumulative_ms=cumulative_ms, budget_ms=budget_ms,
            budget_hours=cfg.coder.wall_clock_budget_hours,
            checkpoint="phase-start-gate",  # round-3 spec-fix 新增，修复 F2；见 D11
        )
    _io.emit({
        "ok": True, "seq": args.seq, "change": entry["change_id"], "phase": args.phase,
        "cumulative_ms": cumulative_ms, "budget_ms": budget_ms,
        "budget_hours": cfg.coder.wall_clock_budget_hours, "exceeded": exceeded,
    })
```

CLI 注册（`cli.py` `phase` 子命令组新增 `budget-check` 子解析器，`--seq`/`--phase` 均必填），错误处理（`state_not_found`/`seq_out_of_range`/`env_missing`）复用既有 `_paths.load_paths`/`_state.read_state` 抛错约定，与 `agent.py::timeout_budget` 同构（Analog A）。

> **round-3 spec-fix 补充说明（修复 F1）**：上方 `_scoped_valid_phases` 示例代码只做范围过滤 + 单记录合法性校验，尚未处理"同名 phase 被多次进入、旧记录被覆盖"的场景（F1 指出的持久化契约缺口）。D10 在此基础上补充了 `prior_attempts_duration_ms` 滚存字段与对应的合并求和逻辑，**D10 的 `_scoped_valid_phases` 版本取代本节示例代码**，`budget_check()` 函数体其余部分（config 加载、`exceeded` 判定、telemetry emit、返回体）不变，仅其内部调用的 `_scoped_valid_phases` 与随后一行 `cumulative_ms = _state.total_duration_ms(scoped) or 0` 的输入语义按 D10 更新（`scoped` 现直接是已合并贡献值的字典，无需改动这一行本身）。

**telemetry 只在 `exceeded=True` 时发**（不是每次查询都发）：与 `verify-tests-rerun` 笼子"成本≈0，仅真失败时 fire"的既有原则一致（`cage-retention-policy` 已确立的模式），避免每个 phase 边界都产生一条"未超限"噪音事件。

### D4 — 调用现场：spine-run.md 6 处插入点，覆盖每一个 phase-start 事件（修复 F1，不留空隙）

> **F1 修复说明**：上一轮 spec-fix 前的版本只在 4 处插入（3a/3b 段首/循环体顶部/3c 段首），刻意跳过"循环体内 fix-rN 之后的 review-rN"与"3d force-archive 重试"两处，理由是"同一段顺序执行、无用户可感知决策点"。语义评审指出这与 spec Requirement 的原文（"下一个尚未开始的 phase MUST NOT 被启动"，未限定粒度）矛盾：预算在 fix-rN 执行期间跨线后，紧随其后的 review-rN、以及 3d 触发的 force-archive 仍会无条件启动，最坏墙钟因此不是设计宣称的"预算耗尽点 + 一个完整 phase"，而可能是"+ 两个完整 phase"（fix 完整跑完 + review 完整跑完，甚至再加一次 force-archive）。本轮采纳 Recommendation 的第一个选项：**收紧实现以匹配已有的 spec 契约**，而不是放宽 spec 契约去迁就实现——因为前者代价更小（多两个调用点，无需改 proposal/spec/重新量化）、且真正兑现了 D-2 裁决原本承诺的近似度。

在 `plugins/agent-spine/commands/spine-run.md`，`npc phase budget-check` 在以下 **6 处**"即将启动一个尚未开始的 phase"之前调用，逐一覆盖 tasks.md 任务 0 确定性枚举出的全部 phase-start 调用点（无遗漏、无跳过）：

1. **3a 段首**（`IMPL=$(npc implement run --seq $SEQ)` 之前，行 243）：查一次预算。首次进入 implement 时 `cumulative_ms` 恒为 0（implement 是首个 phase），此处检查主要是保持"每个 phase 边界都过一次门"的结构一致性，非首要防护点。
2. **3b 段首、进入 review-r0 之前**（`R=$(npc review run --seq $SEQ --round 0)` 之前，行 331）：implement 刚完成，第一个有意义的检查点。
3. **3b 循环体顶部、每次 `npc fix run --seq $SEQ --round $N` 之前**（行 355）：长尾场景的主要拦截点之一——fix-rN 与 review-r(N-1) 反复交替正是墙钟失控的主要来源。
4. **3b 循环体内、`npc fix run` 之后紧随的 `npc review run --seq $SEQ --round $N` 之前**（行 439，本轮新增）：fix-rN 刚跑完，若预算在 fix-rN 执行期间被跨过，此处拦下紧随的 review-rN，不再无条件放行。
5. **3c 段首**（`ARCH=$(npc archive run --seq $SEQ)` 之前，行 462）：review-fix 循环刚判定 blocking==0，archive 前最后一道门。
6. **3d 决策点、force-archive 分支内的 `npc archive run --seq $SEQ` 之前**（行 502，本轮新增）：无论此次 force-archive 是 3d 首次触发（经 stale/max-rounds 到达，此前从未跑过 archive）还是 archive-failed 后的二次重试，都是"启动一个尚未开始/尚未成功完成的 archive phase 尝试"，与 3c 段首同性质，同样需要门禁。

不再存在"某个 phase-start 调用点故意不检查"的粒度取舍——6 处覆盖 tasks.md 任务 0 枚举出的**全部** `npc implement/review/fix/archive run` 调用点（含循环体内后续 review 与 force-archive 二次调用），设计不再宣称任何"跳过"，D-2 承诺的"预算耗尽点 + 一个完整 phase"最坏墙钟因此成立（见 Open Risk 一节，已同步更新）。

调用返回后的分支逻辑（先做 D9 的 fail-closed 校验，再判断 `.exceeded`）：

```bash
BC=$(npc phase budget-check --seq $SEQ --phase <即将进入的 phase 名>)
BC_EXIT=$?
# 先做 fail-closed 校验（D9，修复 F2）：exit code、.ok、.exceeded 类型任一不满足 → 查询失败，
# 与"真实超限"分支互斥，不得混淆（不得因取不到 .exceeded 而误判为 false 从而放行）。
if [ $BC_EXIT -ne 0 ] \
   || [ "$(printf '%s' "$BC" | jq -r '.ok // false')" != "true" ] \
   || ! printf '%s' "$BC" | jq -e '.exceeded | type == "boolean"' >/dev/null 2>&1; then
  if [ -n "$AUTO" ]; then
    DEC=$(npc auto-decide --trigger budget-check-failed --seq $SEQ --apply)
    ACTION=$(printf '%s' "$DEC" | jq -r '.action')   # 通常 skip；连续触发可能被系统性检测判定 abort
  else
    # 交互档：MUST NOT AskUserQuestion（查询本身失败，没有可靠信息支撑向用户提问）
    npc state set-progress --seq $SEQ --status needs-user-decision \
      --reason "budget-check-query-failed-<即将进入的 phase 名>"
  fi
  { 跳过该 change 剩余 phase，进入下一个 change（不是整个 run abort，除非系统性检测触发）; }
elif [ "$(printf '%s' "$BC" | jq -r '.exceeded')" = "true" ]; then
  if [ -n "$AUTO" ]; then
    DEC=$(npc auto-decide --trigger budget-exhausted --seq $SEQ --apply)
    ACTION=$(printf '%s' "$DEC" | jq -r '.action')   # 恒为 skip（D-4：无 continue-retry 分支）
    # 按 skip 语义：继续下一个 change
  else
    # 交互档：MUST NOT AskUserQuestion；直接落 needs-user-decision，打印局面后继续下一个 change
    npc state set-progress --seq $SEQ --status needs-user-decision \
      --reason "budget-exhausted-$(printf '%s' "$BC" | jq -r '.phase')"
  fi
  { 跳过该 change 剩余 phase，进入下一个 change（不是整个 run abort）; }
fi
```

3d 决策表新增两行：

| 触发场景 | `--trigger` 值 |
|---|---|
| 累计墙钟预算超限（下一 phase 前） | `budget-exhausted` |
| 累计墙钟预算门禁查询失败（下一 phase 前） | `budget-check-failed` |

并在 3d 小节紧邻该表处新增说明："`budget-exhausted` 与 `budget-check-failed` 是**唯二**不遵循标准 3d 双档分叉（auto 走 `npc auto-decide`、交互走 `AskUserQuestion`）的触发场景——交互档 MUST NOT 用 `AskUserQuestion` 询问是否续跑或是否忽略查询失败继续，两者均直接落 `needs-user-decision`（前者 D-3，后者 D9）。二者 reason 字符串前缀严格区分（`budget-exhausted-*` vs `budget-check-query-failed-*`），不得混用，以满足'查询失败不得误报为预算超限'（F2）。"

### D5 — auto-decide：新增 `budget-exhausted` trigger，前置分支排除系统性检测

`VALID_TRIGGERS` 新增 `"budget-exhausted"`。`_decide()` 新增分支，位置与形态直接照抄 `merge-evicted` 分支（在系统性阻塞检测判断**之前** `return`，天然满足 D-4 的排除要求，不需要额外的排除条件列表）：

```python
if trigger == "budget-exhausted":
    out.update({
        "action": "skip",
        "reason": "wall-clock-budget-exhausted",
        "set_status": "skipped-auto",
        "skipped_reason": "budget-exhausted",
    })
    return out
```

不给 `continue-retry` 机会（同 `agent-timeout-exhausted` 分支的既有形态，Analog D 已指出）：累计预算耗尽后"再试一次"没有意义，因为累计值不会因重试而下降，只会继续增长。

`auto-decide-trigger-contract` capability 的既有 Requirement（"skill 侧 trigger 词表与代码词表一致"）是通用性断言，不枚举具体 trigger 名，`budget-exhausted` 天然落入其覆盖范围，**不需要修订该 spec**——只需要保证 `tests/test_auto_decide_trigger_contract.py` 的静态扫描能在 spine-run.md 与 `VALID_TRIGGERS` 中同时找到该新值（两处任一遗漏，既有守卫测试会 fail）。

### D6 — 可观察性：新增 `phase.budget_exceeded` telemetry 事件 + 两条 `_CAGE_DEFS` 登记

`telemetry.py::EMIT_FIELD_CONTRACT` 新增：

```python
"phase.budget_exceeded": frozenset({
    "proj_key", "canonical_proj_key", "run_ts", "change_seq", "change_id",
    "phase", "cumulative_ms", "budget_ms", "budget_hours",
    "checkpoint",  # round-3 spec-fix 新增，修复 F2：取值 "phase-start-gate" |
                   # "phase-exit-settlement"，见 D11——区分该条超限记录来自门禁拦截
                   # 还是纯观测的结算检查，不得混为一谈。
}),
```

新增 `emit_budget_exceeded(...)`（签名对应上表字段），由 D3 的 `budget_check()` 在 `exceeded=True` 时调用——这一事件独立于后续走 auto/interactive 哪条路径，检测到超限即发，覆盖"耗尽必须可观察"的用户诉求在两档下的统一入口。

`_CAGE_DEFS` 新增三条：

```python
{"name": "budget-exhausted", "kind": "auto_decide.decision", "trigger": "budget-exhausted", "has_data": True},
{"name": "wall-clock-budget-exceeded", "kind": "phase.budget_exceeded", "trigger": None, "has_data": True},
{"name": "budget-check-failed", "kind": "auto_decide.decision", "trigger": "budget-check-failed", "has_data": True},
```

前两条对齐既有 `agent-timeout-exhausted` 等 `auto_decide.decision` 系列笼子的登记形态（Analog D），前者只在 `--auto` 档触发时计数；后者独立统计"检测到超限"这一事实本身，不受运行档位影响。第三条（D9，修复 F2）单独统计"auto 档因门禁查询失败而 skip 了几次"——与 `budget-exhausted` 分属不同 `_CAGE_DEFS` 条目，避免"查询失败"被误计入"真实超限"的统计口径。三个笼子分别回答三个不同问题："auto 档因预算被 skip 了几次"、"这个仓库到底有多少次真正撞到过预算上限"、"auto 档因门禁查询本身失败而 skip 了几次（基础设施健康度信号）"。

state 侧可查性：交互档的 `needs-user-decision` 状态与 `reason="budget-exhausted-<phase>"` 直接落在 `progress[seq-1]`（既有字段，`npc state get`/`state.md` 可查，Analog E）；auto 档的 `skipped-auto` 状态与 `skipped_reason="budget-exhausted"` 同理。两档均不需要新增 state 字段。

### D7 — 交互档收敛：`needs-user-decision` 直落，跳过 `AskUserQuestion`

`budget-exhausted` 是 3d 决策表中唯一在交互档下也不经 `AskUserQuestion` 的场景（D-3）。实现上，spine-run.md 的 budget-check 分支（D4）在 `AUTO` 未设置时直接调用既有 `npc state set-progress --seq $SEQ --status needs-user-decision --reason ...`（Analog E 已确认该 CLI 与状态值均无需变更），不进入标准 3d 小节的 `AskUserQuestion` 分叉；该 change 随后被跳过（continue 下一个 change），run 本身不中断、不 abort。这与"两档都停"（D-3）不矛盾：停的是**这一个 change 的自动推进**，不是整条 run。

### D8 — 拆除 `category_recurrence_after_sweep_claim`：精确文件级删除清单

按 Analog F 的消费点枚举，逐一确认删除范围（`category_streaks`/`categories_scanned` 及其共享辅助函数完全不动）：

| 文件 | 删除对象 | 保留对象 |
|---|---|---|
| `src/npc/trend.py` | `recurred_categories()`（98-121 行）、`recurred_category_names()`（124-126 行）、`_fix_scanned_ordered()`（59-71 行，仅被前者调用）、`_parse_scanned_csv()`（33-44 行，仅被前者调用） | `category_streaks()`（75-93 行）、`_review_rounds_ordered()`（46-57 行，被 `category_streaks` 与被删函数共用，`category_streaks` 仍需要它） |
| `src/npc/coder.py` | ~433-434/454-455 行：`recurred = _trend.recurred_category_names(phases)` 与 `recurred_categories=recurred` 关键字参数 | `streaks = _trend.category_streaks(phases)` 与 `category_streaks=streaks` 不变 |
| `src/npc/agent.py` | ~244/258 行：同上（`_render_prompt_file` 的第二个独立调用点，Analog F 未列出但确定性搜索命令会枚举出） | 同上 |
| `src/npc/templates.py` | `render_fixer()` 的 `recurred_categories` 形参；`_render_escalation_section()` 的 `recurred` 形参与"复现/未被证实"文案分支；`escalated` 计算式中 `\| set(recurred)` 部分 | `_render_escalation_section()` 保留（形参精简为 `escalated, streaks, threshold`），`escalated = {c for c, n in streaks.items() if n >= threshold}`（纯 streak 判定） |
| `src/npc/pipeline.py` | `_do_review_phase_exit_and_trend()` 内 `recurred_before`/`recurred_after`/`captured["new_recurrences"]` 计算与其后的 `_telemetry.emit_category_recurrence(...)` 循环（约 427-483 行区间） | 函数其余逻辑（`duration_ms`/`blocking_trend`/`categories_seen`/events.jsonl 追加）不变 |
| `src/npc/telemetry.py` | `emit_category_recurrence()`（约 1153-1181 行）；`EMIT_FIELD_CONTRACT["category_recurrence_after_sweep_claim"]`（137-140 行） | `_CAGE_DEFS` 本就未登记该 kind（无需删除任何 cage 条目） |
| `src/npc/spec_report.py` | `_verify_categories_scanned()` 内 `recurred = _trend.recurred_categories(...)` 与 `if recurred: base["verdict"]="unsubstantiated"; base["recurred"]=recurred` 分支（226-269 行区间）；`_aggregate_self_report_verdict()` 内 `if "unsubstantiated" in verdicts: return "unsubstantiated"` 分支（271-278 行区间）；markdown 渲染中 `for rec in cs.get("recurred") or []:` 循环（约 494 行） | 函数其余逻辑（`categories_seen`/`categories_scanned`/`missing` 三态 ok/warn/unverifiable 判定）不变；`unsubstantiated` 移除后 `_aggregate_self_report_verdict` 汇总优先级退化为 `warn > unverifiable > ok`（因为 `unsubstantiated` 是该 verdict 唯一来源，确认删除后不会再有任何路径产生它，见下方求证） |

**求证 `unsubstantiated` 是复现判定唯一来源**：`_verify_regressions()`（162-199 行）只产生 `ok`/`warn`/`unverifiable` 三种 verdict，从未产生 `unsubstantiated`；`_verify_categories_scanned()` 在移除复现分支后同理只剩三态。因此删除后 `_aggregate_self_report_verdict()` 的 `"unsubstantiated" in verdicts` 分支必然恒假，整段連带删除不遗留死代码，也不改变 `spec.report` 事件的 `self_report_summary_verdict` 字段契约（字段仍存在，只是取值集合收窄）。

`plugins/agent-spine/agents/spine-coder.md` 与 `plugins/agent-spine/hooks/verify-subagent-result.sh` 均不引用 `unsubstantiated`/`复现`/`recurred`（已用 `rg` 确认零匹配），**不需要改动**——`categories_scanned=<list>` 的 RESULT 契约文案原样保留（D-6）。

### D9 — 门禁查询失败：fail-closed，新增 `budget-check-failed` trigger（修复 F2；round-2 spec-fix 补充 F3）

`npc phase budget-check` 本身可能失败：state 文件不可读/不存在（`state_not_found`）、`--seq` 越界（`seq_out_of_range`）、`[coder].wall_clock_budget_hours` 配置非法（`ConfigError`，加载即报错，见 D1）、返回体缺少 `.exceeded` 字段/字段类型非布尔（防御性场景）、**或应计且已结束 phase 的 `duration_ms` 缺失/非数值/为负（`BudgetCheckDataError`，见 D3 `_scoped_valid_phases`，round-2 spec-fix 新增，修复 F3）**。这些均是"无法确定是否超限"的失败，MUST NOT 被当作"未超限"处理——D3 原示例代码（`if .exceeded == true`）在查询失败时 `jq -r '.exceeded'` 取到 `null`/空串，字符串比较 `!= "true"` 恒真，从而静默放行下一 phase；这正是语义评审 F2 指出的 fail-open 缺口：核心安全门存在两种合理实现（fail-open / fail-closed），未被 spec 收敛。F3 指出的是同一缺口的另一面：D3 原示例代码对累计值求和用 `total_duration_ms(phases) or 0`，若某已结束 phase 的 `duration_ms` 缺失/非法，`total_duration_ms` 对非法字符串会抛异常（天然 fail-closed），但对负数不做任何拒绝、正常累加——负数会拉低 `cumulative_ms`，可能把一个本该超限的 change 误判为未超限而放行，这与"门禁查询失败"是同一类"数据不可信、不得静默通过"问题，round-2 spec-fix 已在 D3 `_scoped_valid_phases` 中统一堵上（负数与非法类型均在求和前抛 `BudgetCheckDataError`）。

**round-2 spec-fix 澄清（消解 F2 指出的 spec 矛盾）**：本节"查询失败MUST正常参与系统性检测"与 spec 中「预算耗尽不计入跨 change 系统性阻塞判定」Requirement 描述的是**两类不同触发**的不同行为，不是矛盾——前者（`budget-check-failed`）代表基础设施本身不可信（state 损坏、配置非法、累计数据本身异常），MUST 被允许在连续触发时升级为整体中止，理由是"基础设施故障不得被静默吞掉"（编排者裁决，round-2）；后者（`budget-exhausted`）是设计内软阈值命中，继续保持排除。spec.md 的「门禁查询失败时 fail-closed，不得放行」Requirement 与「预算耗尽不计入跨 change 系统性阻塞判定」Requirement 均已在 round-2 spec-fix 中显式补充这一区分（互相 cross-reference），不再存在对同一输入给出两种可能终态的歧义。

修复：调用方（spine-run.md，D4）在读 `.exceeded` 之前，先做与既有 `agent timeout-budget` 调用同构的三层校验（Analog A 已确立的范式，3a 段既有代码：exit code 为 0、`.ok == true`、目标字段类型合法）。三者任一不满足即判定为"门禁查询失败"，与 `.exceeded == true`（真实超限）走互斥分支：

- **`--auto` 档**：`npc auto-decide --trigger budget-check-failed --seq $SEQ --apply`。`VALID_TRIGGERS` 新增 `"budget-check-failed"`：`action=skip, reason="budget-check-query-failed", set_status="skipped-auto", skipped_reason="budget-check-failed"`。**不**放入 `RETRY_TRIGGERS`（查询失败没有"同一 phase 内重试"语义——下次运行到同一插入点会重新查询，天然等价于重试，不需要额外计数字段）。**不**比照 `merge-evicted`/`archive-failed`/`budget-exhausted` 排除在 `_is_systemic_block` 之外——查询失败是基础设施性异常（state 损坏、配置错误），不是设计内软阈值命中，若连续 3 次触发理应被系统性检测判定为 `abort`，与 `implementer-failed` 等真实失败 trigger 同等对待（不新增排除条件，直接沿用 `_decide()` 默认路径）。
- **交互档**：直接 `npc state set-progress --seq $SEQ --status needs-user-decision --reason "budget-check-query-failed-<phase>"`，MUST NOT `AskUserQuestion`（与 D-7 的 budget-exhausted 分支同构：查询本身已经失败，没有可靠信息支撑向用户提出"继续与否"的问题，唯一安全动作是停）。

两档共同点：该 change 剩余 phase 均不再推进，进入下一个 change（不是整个 run abort，除非触发系统性检测）。

**reason 字符串前缀严格区分**（`budget-check-query-failed-*` vs `budget-exhausted-*`），满足 F2"落盘可识别原因、不得误报预算超限"的要求：`npc state get`/`state.md`/telemetry 消费方均可确定性区分"真实超限"与"查询失败"两类事件，不会把一次基础设施异常误统计进 `wall-clock-budget-exceeded` 笼子（D6）。

`auto-decide-trigger-contract` capability 的既有 Requirement（"skill 侧 trigger 词表与代码词表一致"）同 D5，天然覆盖新增的 `budget-check-failed`，不需要修订该 spec，只需保证静态扫描测试在 spine-run.md 与 `VALID_TRIGGERS` 中同时找到该新值。

### D10 — 持久化契约扩展：phase attempt 累计（修复 F1，round-3 spec-fix 新增）

**问题**：`_do_phase_enter`（`pipeline.py:211`）以 phase 名为 key 整体覆写 `entry["phases"][phase] = {...}`——同名 phase 被重新进入（implement 超时重派 3a、fix-rN 同轮次失败重试、archive 失败后经决策点 force-archive 二次尝试，均在 spine-run.md 中"回到对应阶段重试"）时，上一次已结束尝试的 `duration_ms` 被直接覆盖丢失。D3 的累计口径只读 `progress[seq-1].phases` 现存快照，一旦某 phase 名累计被重新进入 ≥2 次，更早尝试的时长即从累计值中永久消失——这正是 F1 指出的"反复重派耗时漏算"缺口，且与本 change 的原始动机数据（implement p95=14303s、既有 timeout-budget 允许最多 5 次超时重派）直接相关：长尾场景恰恰是重试最频繁的场景。

**修复**：`_do_phase_enter` 在写入新尝试记录前，若 `phases[phase]` 已存在（即这是同名 phase 的第 N+1 次尝试，N≥1），MUST 把该已存在记录已经产生的贡献值滚存进新记录的 `prior_attempts_duration_ms` 字段，不得丢弃：

```python
def _do_phase_enter(p, seq, phase, *, extra=None):
    ...
    def mutate(state: dict) -> None:
        entry = _get_entry(state, seq)
        if not entry.get("base"):
            ...
        phases = entry.setdefault("phases", {})
        existing = phases.get(phase)
        prior_ms = 0
        attempt_n = 1
        if existing:
            # 同名 phase 被重新进入：把上一条记录（无论 status=done 还是 failed）
            # 已产生的贡献值滚存，不丢弃（round-3 spec-fix 新增，修复 F1）。
            prior_ms = int(existing.get("prior_attempts_duration_ms") or 0)
            if existing.get("duration_ms") is not None:
                prior_ms += int(existing["duration_ms"])
            attempt_n = int(existing.get("attempt") or 1) + 1
        phases[phase] = {
            "status": "in-progress",
            "started_at": started_at,
            "started_ms": started_ms,
            "attempt": attempt_n,
            "prior_attempts_duration_ms": prior_ms,
            **extra,
        }
        captured["change_id"] = entry["change_id"]
        captured["base"] = entry["base"]

    _state.update_state(p.state_json, p.state_md, mutate)
    ...
```

`attempt`（1-based 尝试序号）与 `prior_attempts_duration_ms`（该 phase 名此前全部已结束尝试的时长之和）均为新增字段，向后兼容——历史记录（本 change 上线前落盘、无这两个字段）读取时按 `attempt=1`/`prior_attempts_duration_ms=0` 处理。`_do_phase_exit` **不改动**：仍只计算并写入*本次*尝试的 `duration_ms`（`done_ms - started_ms`），语义不变——"这次尝试跑了多久"与"这个 phase 名此前所有尝试总共跑了多久"是两个独立字段、职责分离；`state.md` 渲染（D2 既有 `total_duration_ms`）继续只读 `duration_ms`，行为不变（若未来需要在 `state.md` 展示全部尝试总和是另一个消费方的独立需求，不在本 change 范围内，Non-Goal 不扩大）。

**budget-check 读取侧同步改动**：D3 的 `_scoped_valid_phases` 新增对 `prior_attempts_duration_ms` 的合法性校验（非 `None` 时须为非 bool 的 `int`/`float` 且 ≥ 0，否则同样抛 `BudgetCheckDataError`——数据不可信同样 fail-closed，不静默当 0），并把参与求和的"贡献值"由单纯的 `duration_ms` 改为 `duration_ms + (prior_attempts_duration_ms or 0)`：

```python
def _scoped_valid_phases(phases: dict) -> dict:
    """按 D1 范围过滤 + 合法性校验 + 跨尝试合并求和（round-3 spec-fix 更新，修复 F1）。
    返回值直接是"phase 名 -> 已合并贡献值"的字典，供 total_duration_ms 求和。"""
    scoped = {k: v for k, v in phases.items() if _IN_SCOPE_PHASE_RE.match(k)}
    coalesced: dict = {}
    for k, v in scoped.items():
        entry = v or {}
        d = entry.get("duration_ms")
        prior = entry.get("prior_attempts_duration_ms")
        status_done = entry.get("status") in ("done", "failed")
        if prior is not None and (
            isinstance(prior, bool) or not isinstance(prior, (int, float)) or prior < 0
        ):
            raise BudgetCheckDataError(
                f"phase {k!r} 的 prior_attempts_duration_ms 非法：{prior!r}"
            )
        if d is None:
            if status_done:
                raise BudgetCheckDataError(
                    f"phase {k!r} 已标记完成但缺少 duration_ms"
                )
            continue  # 未完成 phase 允许没有 duration_ms（正常在途状态）
        if isinstance(d, bool) or not isinstance(d, (int, float)) or d < 0:
            raise BudgetCheckDataError(
                f"phase {k!r} 的 duration_ms 非法：{d!r}"
            )
        # 贡献值 = 本次尝试时长 + 此前全部已结束尝试滚存时长（修复 F1）
        coalesced[k] = {"duration_ms": d + int(prior or 0)}
    return coalesced
```

`budget_check()` 内 `cumulative_ms = _state.total_duration_ms(scoped) or 0` 一行不变——`scoped` 现在直接是已合并贡献值的字典，`total_duration_ms` 本身（D2 既有约定）不改。

**求证"各自计入恰好一次"**：某 phase 名被进入 K 次（前 K-1 次均已结束并被覆盖，第 K 次为 `phases` 字典中现存的唯一记录）。第 i 次（i<K）尝试的时长在第 i+1 次进入时被滚存进新记录的 `prior_attempts_duration_ms`，逐次累加；因此第 K 次记录的 `prior_attempts_duration_ms` 恰好等于前 K-1 次尝试时长之和。budget-check 读取该 phase 名时只存在这一条现存记录，其贡献值 = 第 K 次 `duration_ms`（若已结束）+ `prior_attempts_duration_ms` = 全部 K 次尝试时长之和——每次尝试的时长恰好被计入累计一次，不重不漏，旧记录已被覆盖、不会作为独立条目被重复读取。

**Migration Plan 影响**：历史（本 change 上线前）落盘的 phase 记录不含 `attempt`/`prior_attempts_duration_ms` 字段；`_scoped_valid_phases` 对 `prior is None` 的既有记录按 `prior_attempts_duration_ms=0` 处理（"此前无滚存"），完全兼容、不需要任何回填迁移脚本。

### D11 — 结算观测：`_do_phase_exit` 内置纯观测检查（修复 F2，round-3 spec-fix 新增）

**问题**：D4 的 6 处门禁调用点全部发生在"某个尚未开始的 phase 即将启动"之前。若超限恰好发生在**最后一个会被执行的 phase**（典型情形：archive）执行期间，且该 phase 之后不再有下一个尚未开始的 phase 需要门禁检测——无论该 phase 是顺利成功归档，还是失败后经决策点直接收敛为终态（不再 force-archive）——则不会有任何后续的 `npc phase budget-check` 调用发生，超限这一事实永远不会被检测、不会产生任何记录，违反"预算耗尽必须可观察"的无条件表述。

**修复（采纳编排者裁决的第一个选项：为每个 phase-exit 补一次纯观测结算检查）**：在 `pipeline.py::_do_phase_exit`（唯一的、覆盖 implement/review-rN/fix-rN/archive 全部四类 in-scope phase 的 phase-exit 收口函数——`_events._validate_phase` 已保证只有这四类 phase 名会走到这里）内部新增一次结算观测调用，在每次 phase-exit（无论 `status` 是 `"done"` 还是 `"failed"`）完成 state 落盘之后触发：

```python
def _do_phase_exit(p, seq, phase, *, status, extra=None, progress_updates=None):
    ...
    _state.update_state(p.state_json, p.state_md, mutate)
    ...
    # 结算观测（round-3 spec-fix 新增，修复 F2）：纯观测，不得影响本次 phase-exit 的既有
    # 返回值/副作用；任何异常均吞掉、不向上传播（观测检查本身失败 MUST NOT 让一个已经
    # 成功落盘的 phase-exit 报错）。不调用 auto-decide、不改 progress.status，只在检测到
    # 超限时 emit telemetry。
    try:
        _emit_budget_settlement_observation(p, seq, phase, captured["change_id"])
    except Exception:
        pass
    return {"duration_ms": duration_ms, ...}


def _emit_budget_settlement_observation(p, seq, phase, change_id) -> None:
    """读一次当前累计（复用 D10 的合并求和逻辑），超限则 emit 与门禁路径同 kind
    但 checkpoint 字段不同的 telemetry 事件。不做任何 fail-closed 校验——数据异常时
    静默跳过（观测缺失好过让一次已完成的 phase-exit 因观测失败而报错）；这与门禁路径的
    fail-closed（数据异常时必须拒绝放行）刻意不同：门禁在"是否允许继续推进"上必须保守，
    观测检查只是锦上添花的可见性，不能反过来变成新的失败点。
    """
    state = _state.read_state(p.state_json)
    entry = state["progress"][seq - 1]
    phases = entry.get("phases") or {}
    scoped = _events._scoped_valid_phases(phases)  # 沿用 D10 合并逻辑；异常由外层 catch
    cumulative_ms = _state.total_duration_ms(scoped) or 0
    cfg = load_config(p.repo_root)
    budget_ms = int(cfg.coder.wall_clock_budget_hours * 3600 * 1000)
    if cumulative_ms >= budget_ms:
        _telemetry.emit_budget_exceeded(
            proj_key=p.proj_key, canonical_proj_key=p.canonical_proj_key,
            run_ts=p.run_ts, change_seq=seq, change_id=change_id,
            phase=phase, cumulative_ms=cumulative_ms, budget_ms=budget_ms,
            budget_hours=cfg.coder.wall_clock_budget_hours,
            checkpoint="phase-exit-settlement",
        )
```

`events.py::budget_check()`（D3 门禁路径）的既有 `emit_budget_exceeded(...)` 调用同步新增 `checkpoint="phase-start-gate"` 字面量参数——两条调用路径均**硬编码**各自的 `checkpoint` 值，不经任何 CLI 参数传入，因此不构成"新增 CLI 参数"（`npc phase budget-check` 的命令行接口本身零改动，`--seq`/`--phase` 两个既有必填参数不变）。`telemetry.py::EMIT_FIELD_CONTRACT["phase.budget_exceeded"]` 新增 `checkpoint` 字段（取值域 `{"phase-start-gate", "phase-exit-settlement"}`，见 D6），消费方（人工排查、telemetry 统计）据此字段区分"这条超限记录是否对应一次真实的门禁拦截"，满足"观测事件与门禁事件 MUST 可区分"的裁决要求。

**为什么放在 `_do_phase_exit` 而非在 spine-run.md 的 6 个门禁插入点旁再手工加观测调用**：`_do_phase_exit` 是全部四类 in-scope phase（含每一轮 review-rN、每一轮 fix-rN 的退出点——D4 的 6 处门禁只覆盖各自的"下一个 phase 启动前"，粒度是"即将启动"而非"每一个已结束"）的唯一收口点，天然、无遗漏地覆盖"每一个已结束 phase"，不需要编排者（spine-run.md）逐一手工插入、不会因为下一次改动 spine-run.md 而被遗漏——比在 bash 脚本里再手工加对称的观测调用更不容易复发"漏插入点"类问题（这正是 F1 在 round-1/round-2 中反复出现的模式：新增调用点被遗漏)。因此本轮修复 **不需要对 `plugins/agent-spine/commands/spine-run.md` 做任何改动** 即可满足 F2；6 处既有门禁调用点（D4）保持不变。

**失败静默的边界**：`_emit_budget_settlement_observation` 内部任何异常（state 不可读、config 非法、`BudgetCheckDataError`）均在 `_do_phase_exit` 处被 `except Exception: pass` 吞掉——这是刻意设计，不是掩盖 bug：结算观测是可见性增强，不是安全门；`_do_phase_exit` 的核心职责（落盘 phase-exit 结果）已经在此之前完成，MUST NOT 因为一次观测性质的额外调用失败而让整个 phase-exit 操作报错、进而级联影响调用方（`record_implement`/`record_fix`/`run_archive`）的返回值。真正的安全门（fail-closed）仍然只存在于 D9 描述的门禁路径。

### D12 — `_is_systemic_block` 占比规则排除 budget-exhausted（修复 F3，round-3 spec-fix 新增）

**问题**：`auto_decide.py::_is_systemic_block` 的规则 2（skipped-auto 占比 ≥ `SYSTEMIC_SKIP_RATIO` 且绝对数量 ≥ `SYSTEMIC_SKIP_MIN` → 判定系统性阻塞）对 `progress` 中全部 `status == "skipped-auto"` 的 entry 一视同仁地计数，不区分 `skipped_reason`。D5 已确保 `budget-exhausted` 自身的决策分支在系统性检测判断**之前** `return`（不触发规则 1 的"连续同 trigger"判定），但规则 2 是**其它 trigger** 的决策（例如某个真实的 `implementer-failed`）调用 `_decide()` 时才会跑到的、对**全局 progress** 的统计——此时之前若干个 change 因预算耗尽被跳过留下的 `status=skipped-auto` 记录仍会被规则 2 计入分子分母，可能在与一个无关的真实失败叠加后越过阈值，让"预算耗尽不计入跨 change 系统性阻塞判定"这条 Requirement 在规则 2 的路径上失效——这正是 F3 指出的缺口：spec.md 只用连续同 trigger 的 Scenario 验证了排除，未覆盖占比维度。

**修复**：规则 2 的分子（skipped 计数）与分母（total）均排除 `skipped_reason == "budget-exhausted"` 的 entry，视其为"未参与本次判定"：

```python
def _is_systemic_block(progress: list[dict], trigger: str) -> bool:
    if not progress:
        return False

    # 规则 1（不变）：同一 trigger 连续出现……

    # 规则 2：skipped-auto 占比——排除因预算耗尽被跳过的 change
    # （round-3 spec-fix 新增，修复 F3）。budget-exhausted 是设计内软阈值命中，
    # MUST NOT 参与系统性阻塞判定的任何检测维度（spec.md「预算耗尽不计入跨 change
    # 系统性阻塞判定」Requirement，round-3 spec-fix 明确该排除适用于全部维度，
    # 不只是规则 1）；budget-check-failed（基础设施异常）不享受此排除，正常计入
    # （与 D9 的既有区分一致）。
    def _is_budget_exempt(e: dict) -> bool:
        return e.get("status") == "skipped-auto" and e.get("skipped_reason") == "budget-exhausted"

    skipped = sum(
        1 for e in progress
        if e.get("status") == "skipped-auto" and not _is_budget_exempt(e)
    )
    total = sum(1 for e in progress if not _is_budget_exempt(e))
    if total and skipped >= SYSTEMIC_SKIP_MIN and skipped / total >= SYSTEMIC_SKIP_RATIO:
        return True

    return False
```

**为什么分母也排除，而不是只排除分子**：若只排除分子（不计入 skipped 计数）但保留分母（仍计入 total），预算跳过的 change 会稀释比例、人为压低 ratio，反而可能**掩盖**一批真实失败已达阈值的情形（分母被抬高，同样数量的真实失败算出的占比更小，更难触发）——这与"budget-exhausted 完全不参与该判定"的语义不符，也不是"从判定中排除"应有的效果。分子分母同时排除，等价于"只针对非预算跳过 change 子集重新计算一次系统性阻塞判定"，这是对"不计入判定"最忠实的实现（与 D5 对规则 1 的处理方式一致——`budget-exhausted` 自身的决策直接不参与规则 1 的计数逻辑，不是被弱化计数）。

**边界情况**：若排除后 `total == 0`（即 progress 中全部 entry 都是预算耗尽跳过），规则 2 直接判定 `False`（不构成系统性阻塞）——纯预算耗尽的连续跳过本就应当被规则 1 与规则 2 双双豁免，这与既有"连续多个 change 命中预算不触发整体中止" Scenario 一致。

## Open Risk（MUST NOT 隐去）

**最坏墙钟 = 预算耗尽点 + 一个完整 phase。** 以 implement p95 = 14303s（约 4 小时）估算，8 小时预算下单个 change 的最坏实际墙钟约为 **12-13 小时**（预算判定在 phase 边界发生，若预算恰好在一个长 phase 刚开始时仍处于"未超限"状态、该 phase 内部又跑满 p95 时长，该 phase 仍会跑完）。此估算在本轮修复后**如实成立**——D4 已把门禁扩到全部 6 处 phase-start 事件（含循环体内 fix 之后的 review、force-archive 重试），不再有"预算耗尽后仍可能额外跑完一整个 fix+review 对"的缺口（F1 修复前该缺口曾使最坏墙钟实际可达"+ 两个完整 phase"，见 D4 顶部的修复说明）。

**为什么接受这个代价而不追加复杂度去掐断它**（D-2 已裁决，此处重申其权衡）：

1. 相对现状最长 109.7 小时的长尾，12-13 小时的近似上界已经把最坏情况压缩到约 1/9，收益已经充分兑现（proposal 动机数据估算按 8 小时封顶回算可省约 47% 计算时间）。
2. 要把最坏情况进一步压到"恰好 8 小时"，需要把剩余预算折算成本次 spawn 的 timeout 上限，这意味着单次 agent `timeout-budget` 与累计墙钟预算两个层级必须互相感知——这是 D-2 明确否决的耦合，复杂度收益比不划算。
3. 本设计从一开始就没有承诺"精确 8 小时截止"，而是"足够近似、足够简单、足够可观察"——这与 8 小时本身也只是一个软阈值（非法规硬限）的定位一致；D4 修复后达成的是"门禁覆盖无遗漏"，不是"精确截止"，二者不矛盾。

## Migration Plan

1. 全部为新增字段/新增 CLI 子命令/新增 trigger/新增 telemetry kind，`plan-state.json` 的 `schema_version` 不变——包括 round-3 spec-fix 新增的 `phases[phase].attempt`/`phases[phase].prior_attempts_duration_ms`（D10，修复 F1）与 `phase.budget_exceeded` 事件新增的 `checkpoint` 字段（D11，修复 F2）：均是在既有结构上新增字段，不改变既有字段的类型或含义，历史记录缺失这些字段时按 D10/D11 描述的默认值（`prior_attempts_duration_ms=0`）兼容读取，无需回填迁移脚本。
2. `[coder].wall_clock_budget_hours` 未配置时默认 8.0，历史项目级 TOML 文件无需任何改动即可继续工作。
3. `category_recurrence_after_sweep_claim` 历史 telemetry 事件（已落盘的 jsonl 行）不做任何清理或迁移——它们是 append-only 历史记录，`_CAGE_DEFS` 本就未登记该 kind（不参与 `npc telemetry cages` 统计），移除 `EMIT_FIELD_CONTRACT` 登记只影响**未来**的结构不变量测试（`tests/test_structural_invariants.py` 只扫描当前代码里的 `emit_event(...)` 调用点字面量，不回溯历史文件），历史文件保持原样、不引发任何读取错误（消费方对未知字段/未知 kind 均是宽松读取）。
4. 回滚：移除本 change 的全部增量代码即可；`wall_clock_budget_hours` 配置项即使残留在某项目的 TOML 文件里，对不认识它的旧版本 `load_config` 也无影响（`coder_raw.get(...)` 式解析对多余键宽松忽略）。

## Risks / Trade-offs

- **[8 小时是否适合所有 change]** 中位数 change 仅 0.6 小时，8 小时预算对绝大多数 change 是形同虚设的软兜底，不影响日常使用；仅在异常长尾场景生效，符合"不打扰健康路径"的设计目标。
- **[phase 边界判定仍有约 4 小时（p95）的量化误差]** 门禁已覆盖全部 6 处 phase-start 事件（D4，修复 F1，不再有"跳过某个调用点"的缺口），但判定本身仍只发生在 phase 边界，不掐断正在执行的 phase（D-2 裁决）——已在 Open Risk 一节显式量化（最坏约 12-13 小时）并接受，不重复展开。
- **[门禁查询失败与真实超限依赖两条独立的 reason 前缀区分]** `budget-check-failed`（查询失败）与 `budget-exhausted`（真实超限）落盘的 reason 字符串前缀不同（D9，修复 F2），消费方（人工排查、telemetry 统计）必须按前缀区分，不能只看"该 change 被 skip 了"就假定是预算超限——这是本 change 引入的一个新的、需要消费方知晓的约定，已通过 D9 的字符串前缀设计与两个独立 `_CAGE_DEFS`/trigger 降低误读风险。
- **[`--phase` 参数依赖调用方正确传入]** `budget-check` 的 `--phase` 仅用于 reason 字符串与 telemetry 上下文，不参与累计值计算本身（D3），即使调用方传错 phase 名（只要满足 `VALID_PHASE_RE` 格式即可通过校验），也只影响可观测性文案的准确度，不影响判定正确性——真正的判定完全基于该 change 已落盘的全部 `phases` 求和。
- **[拆除 `category_recurrence` 后损失了什么]** 明确损失："自报之后又复现"这一具体信号不再被检测、不再强制升级 fix prompt 格式、`unsubstantiated` verdict 不再出现在 spec-report。用户已在 proposal 动机数据中给出复发率数据支撑此判断（856 次/14 天复发，信号本身不可信）；`category_streaks`（连续 streak）机制仍然覆盖"同一 category 反复出现"这一更粗粒度但更可信（不依赖自报，直接读 review 结果）的信号，不是完全裸奔。

## Open Questions

无。六条关键裁决已在 Pattern Mapping 段落记录并在 Decisions D1-D8 中兑现；D9 为 round-1 spec-fix 新增（修复 F2），不改变原六条用户裁决，只是把 D3 已经隐含的"查询失败必须保守停止"（Context 一节已提及）落实为可测试契约。round-2 spec-fix 在 D2/D3/D9 补充了范围过滤与合法性校验细节（修复 F3）、在 spec.md 与 D9 中显式区分"预算耗尽"与"门禁查询失败"两类触发在系统性阻塞检测中的不同参与方式（修复 F2）、在 `spec-report` capability 新增 MODIFIED delta 收窄自报核验 verdict 取值域（修复 F1）——三处均是对既有裁决的精确化与一致性收敛，不引入新的用户裁决点，不扩大范围。

round-3 spec-fix 新增 D10（修复 F1：同名 phase 重复尝试的持久化契约扩展，`attempt`/`prior_attempts_duration_ms` 字段）、D11（修复 F2：`_do_phase_exit` 内置纯观测结算检查，覆盖终末 phase 跨线后无下一 phase 供门禁检测的缺口，采纳编排者裁决第一个选项）、D12（修复 F3：`_is_systemic_block` 占比规则排除 budget-exhausted）——三者均是对既有裁决（D-2/D-4/预算耗尽必须可观察/预算耗尽不计入系统性阻塞判定）在更细粒度场景下的精确化落实，不引入新的用户裁决点，不与既有 D1-D9 冲突，且严格遵守范围纪律：不与单次 agent timeout-budget 耦合（D10 只调整 `_do_phase_enter`/`budget-check` 内部字段，不触碰 `agent.py`）、不为 spec 侧 phase 新建计时落点（D10/D11 均只作用于 `progress[seq-1].phases` 覆盖的四类既有 in-scope phase）、不新增 CLI 参数（D11 的 `checkpoint` 字段由代码路径硬编码，不经任何新增或既有 CLI flag 传入）、不扩到 `max_rounds`/`verify-tests-rerun`/telemetry cages 观测偏差/archive 失败率。
