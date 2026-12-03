# Excalibur 解题引擎重构方案（ARTEX 对标版）

> 目标：**提高解题成功率**，其次**提高单位时间/单位 token 的推进效率**。
> 约束：保留本项目的**确定性控制面**（零 LLM 调度），不迁移 Go/PostgreSQL，不重写为四角色。
> 对标基线：ARTEX-main（`agent/worker.go`、`server/engine.go`、`agent/planner.go`、`agent/wrapup.go`、`agent/taskclock.go`、`agent/goals.go`、`agent/coldgraph.go`）。

---

## 0. 结论先行

ARTEX 真正值得抄的不是"双图 + 四角色 + 800ms debounce"这些外形，而是六条**机制不变量**：

| # | ARTEX 机制 | 它解决的问题 | 我们的现状 |
|---|---|---|---|
| M1 | **意图即工作单元**（intent 一句话、单一职责、全程在场、独立 transcript 可续跑） | 任务边界漂移；被掐断后从头再来 | Idea 已存在，但不是"可续跑的工作单元" |
| M2 | **预算 + 结算（settlement）合一**：撞步数/墙钟 → 隐藏探测工具、强制写回、再收尾 | "探到一半被掐断 = 白干" | 有两阶段 conclude，但 `max_iterations` 走的是失败语义，收尾只有 2 轮 |
| M3 | **终态语义分流**：`done / exhausted / blocked / stopped` 各自不同的重派策略 | 把"被预算掐断"当"已覆盖"，把"网络抖动"当"此路不通" | 只有 `failed` 一个桶，全部 `failed` |
| M4 | **必产地板（hard floor）**：目标未达成且无 open/running 意图时必须产出方向 | 探索停摆却静默结束 | 图一空就判 `EXHAUSTED`（见 §3.4，这是当前最大的成功率杀手） |
| M5 | **运行中纠偏（steer）**：向在跑的 worker 注入方向修正，而不是杀掉重派 | 发现跑偏只能 kill，浪费已花的 token | 只有 `request_stop` + observer 提醒（提醒不改变方向） |
| M6 | **写回纪律**：边发现边写、只写增量、一条一方向、observed/inferred 分离、版本匹配≠漏洞 | 账本被碎片污染；假 finding 误导后续所有决策 | worker.md 已有部分纪律，缺置信度与反碎片化 |

我们的架构（`Dispatcher` + `Policy` + `SolverPool` + Idea/Memory 账本 + 外置 `TerminationEvaluator`）与 ARTEX 的"确定性调度 + LLM worker"思路一致，**不需要换骨架**。差距集中在 M1–M6 这六条"协议层"上——它们恰好都是成功率项，而不是吞吐项。

因此重构的定性判断：

> **上一版方案把"多工具并发"排在 P0 是错位的**。并发只影响单位时间吞吐；当前真正在丢题的是"被掐断即判失败→立刻判图静止→提前终止"这条链路。P0 必须是**意图契约 + 结算协议 + 终态语义**，并发降到 P1。

---

## 1. ARTEX 机制的代码级证据（便于复核）

| 机制 | 位置 | 关键实现 |
|---|---|---|
| 意图常驻 system prompt（不被压缩掉） | `agent/worker.go:384-421` | 意图块 + 意图锚定资产 + 启动指令追加到 system 尾部；全局态势放首条 user 消息（可降级） |
| 预算命中即结算 | `agent/worker.go:425-469` | `Settlement{Prompt, DisabledTools:["Bash"], MaxTurns:10}`；`MaxDuration` 到点打断在跑工具并就地收尾 |
| 收尾词按原因分流 | `agent/wrapup.go:28-48,115-173` | per-run 词 vs 任务超时词；`PromptByReason` 按实际 `TerminalReason` 现场挑 |
| 任务 deadline 夹逼单次预算 | `agent/taskclock.go:38-54` | `min(自身预算, 距 deadline 剩余)`，且区分"被夹逼"与"未被夹逼" |
| 终态语义 | `server/engine.go:1133-1150` | `err→blocked`、`MaxTurns→exhausted`、`Timeout→exhausted`、`killed→stopped` |
| 重派规则 | `agent/planner.go:323-333` | `done` 不原样重派；`exhausted` 看 trace 续派；`blocked` 直接重派；同一否定方向至多复核一次 |
| 必产地板 | `agent/planner.go:303,457-461` | 无 open/running 意图时**必须**产出 ≥1 意图，不允许 0 产出空转 |
| 运行中纠偏 | `server/engine.go:497-621` | `steerBox` 在 `PreToolUse` 处拦截工具调用，把纠偏消息交给模型重规划 |
| 空转续跑 | `server/engine.go:554-619` | 仅有思考、无正文无工具 → 注入续跑指令（每条意图限 2 次） |
| 触发上下文 | `agent/planner.go:173-215` | 每轮告诉 planner "因何唤醒"（哪个意图结束、产出什么、哪些 fact id） |
| 写回纪律 | `agent/worker.go:230-243` | 一条意图尽量只写一条 fact；只写增量；只写真实看到的；`observed/inferred` |
| 冷热分层 | `agent/coldgraph.go`、`compaction.go` | 热集=活跃意图的上游闭包；冷节点折叠为 digest，避免图无限膨胀 |

---

## 2. 目标架构（改造后的一轮循环）

```
                    ┌──────────────── 事件（solver 结束 / finding / hint / 预算告警）
                    ▼
  ┌───────────────────────────────────────────────────────────────┐
  │ Dispatcher（确定性，零 LLM）                                   │
  │  snapshot → Termination → Policy → execute → debounce/兜底 tick │
  └───────┬───────────────────────────────────────┬───────────────┘
          │ 派发（意图契约 v2）                     │ 纠偏 / 停止
          ▼                                        ▼
  ┌────────────────────────────┐        ┌──────────────────────────┐
  │ SolverPool（N 槽位，CAS 认领）│──────▶│ 运行中注入（steer 队列）  │
  └───────┬────────────────────┘        └──────────────────────────┘
          │ 预算 = min(步数, 软超时, 任务剩余)
          ▼
  ┌───────────────────────────────────────────────────────────────┐
  │ Agent Loop                                                     │
  │  主线探测 ──预算命中──▶ 结算阶段（工具收缩为账本+只读，8 轮）    │
  │      │                        │                                │
  │      └── 每次写回 ────────────┴──▶ 账本（Idea/Memory/Trace）     │
  └───────────────────────────────────────────────────────────────┘
                                    │
                                    ▼
                     终态：done / exhausted / blocked / stopped / verified / failed
                                    │
                                    └─▶ 触发下一轮（含"因何唤醒"上下文）
```

四个新增部件：**意图契约**（§3.1）、**结算协议**（§3.2）、**终态与重派**（§3.3）、**触发与纠偏**（§3.5/§3.6）。

---

## 3. 设计详述

### 3.1 意图契约（Intent Contract v2）——对应 M1

**问题**：现在 `idea_upsert` 只存一句 `text`（外加 v11 的 `depends_on` / `asset`），`task` 派单只校验 `len(description) < 40`。于是：

- 同一个方向被不同 Solver 用不同措辞重复认领；
- 交接包可以写得"看起来很长但无法验证"；
- 被掐断后无法判断"做到哪一步了"。

**设计**：Idea 升级为结构化契约，写入时**确定性校验**（不是提示词要求）：

| 字段 | 必填条件 | 用途 |
|---|---|---|
| `text` | 总是 | 一句话：**对哪个目标 + 做什么 + 为什么** |
| `asset` | 有 target 时必填 | 锚定资产，用于去重/并发控制/覆盖度 |
| `hypothesis` | 总是 | 可被证伪的判断（"存在 SQLi 因为 …"） |
| `verify_method` | 总是 | **如何验证**（命令/请求形态），一条就够 |
| `expected_evidence` | 总是 | 期望看到什么才算成立（flag / 回显 / 报错特征） |
| `depends_on` | 可选 | 已有 `idea:/todo:/fact:` 三前缀 |
| `parent_ids` | 可选 | 由哪些 fact/idea 综合而来（血缘） |
| `attempt` / `max_attempts` | 系统维护 | 重派预算（默认 2） |
| `last_outcome` | 系统维护 | `done/exhausted/blocked/stopped` + 一句话摘要 |

**确定性去重（关键）**：复用 `ctfagent/observer/detector.py:similarity()`，对新 Idea 与"未终止 + 最近 20 条已终止"的 Idea 做归一化相似度比较：

- `≥ 0.85` 且同 `asset` → **拒绝写入**，返回"已有相近方向 #id，请改为复核或换打法"；
- `0.6 ~ 0.85` → 允许写入，但强制带 `parent_ids` 指向相近方向（形成"复核"血缘，便于后续统计死路重复率）。

这条规则替代了 ARTEX 里"靠 LLM 自己比对去重"的做法——我们用代码做，更便宜也更可靠。

**交接包同步结构化**：`HANDOFF_TEMPLATES` 从"通用叮嘱"改为"契约回填"：

```
【explore】方向 #<id>：<text>
- 目标资产：<asset>
- 假设：<hypothesis>
- 验证方式：<verify_method>
- 成立判据：<expected_evidence>
- 前置：<depends_on 及满足状态>
- 上次尝试（若有）：<last_outcome + trace 摘要>
只做这一条。发现新方向用 idea_upsert 声明，不在本任务展开。
```

**改动点**：`state/ideas.py`、`storage/migrations/012_intent_contract.sql`、`storage/repos.py`（IdeaRepo）、`tools/builtin/idea_tools.py`、`orchestrator/policy.py: IdeaView`、`orchestrator/dispatcher.py: HANDOFF_TEMPLATES`。

**验收**：构造 10 组"同义不同措辞"的方向，8 组以上被去重拦截；旧库迁移后旧 Idea 全部可读（缺字段按空处理，不阻塞调度）。

---

### 3.2 预算与结算协议（Settlement）——对应 M2

**问题**：`agent/loop.py` 撞 `max_iterations` 时置 `status="max_iterations"`，`solver_pool` 把它映射成 `runner_max_iterations` → 最终 idea 被 `_force_fail_idea()` 判 `failed`。**"探到一半被掐断"与"这条路走不通"被写成同一件事**，然后 §3.4 的图静止判定立刻终止整个挑战。

**设计**：把"预算"与"结算"变成一等公民。

1. **统一预算对象**（新增 `ctfagent/agent/budget.py`）：

```python
@dataclass(frozen=True)
class AgentBudget:
    max_iterations: int          # 步数
    max_seconds: float           # 单次墙钟（软超时）
    hard_seconds: float          # 硬兜底（结算期之后才生效）
    task_remaining: float | None # 任务 deadline 剩余（夹逼）

    def effective_seconds(self) -> float: ...   # min(max_seconds, task_remaining)
    def phase(self, elapsed, iterations) -> Literal["explore", "settle", "hard_stop"]: ...
```

`phase()` 是纯函数、可穷举单测——与本项目"控制面可测"的风格一致。

2. **主线 → 结算的切换**：
   - `explore` 阶段命中步数或软墙钟 → **不结束运行**，进入 `settle`；
   - `settle` 阶段：同一 conversation 续跑，`tool_names` 收缩为 **账本工具 + 只读工具**（复用 `_conclude_tools()` 的思路，但改成"同会话续跑"而非新起一次 run），`max_iterations = solver.settlement_turns`（默认 8）；
   - `hard_stop` 只作最后兜底：结算期自身超时才硬停。

3. **收尾词按原因分流**（直接照搬 ARTEX `wrapup.go` 的思路，改成我们的话术）：

| 触发原因 | 收尾指令要点 |
|---|---|
| 步数耗尽（per-run） | 停止探测；把已识别未写回的**逐条**写回；最后一句纯文本总结 |
| 软超时（per-run） | 同上 + "不要在收尾阶段重跑任何命令" |
| 任务到点（task deadline） | 同上，且明确"这是整场探索的结束，不是本次 run 的结束" |
| 人工停止 | 只写回，不探测，不复盘 |

4. **写回计数作为终态判据**：结算后统计本 run 的新增 memory/idea 转换数（ARTEX 的 `WriteCounts`）。`0` 写回 → 才允许走系统兜底 `_fallback_conclude`；有写回 → 绝不覆盖 Solver 自己的结论。

**改动点**：`agent/budget.py`（新）、`agent/loop.py`（`phase` 驱动主循环与工具集）、`orchestrator/solver_pool.py`（`_conclude` 改为结算阶段调度、`CONCLUDE_INSTRUCTION` 按原因分模板）、`config.py: SolverConfig`。

**验收**：
- 把 `max_iterations=3` 的 solver 强制掐断，断言：`status=exhausted`（不是 error）、结算阶段被调用、账本至少新增 1 条、idea 进入 `pending(attempt=1)` 而不是 `failed`；
- 已写回 ≥1 条的 run，兜底逻辑不执行（不产生重复 failure memory）。

---

### 3.3 终态语义与重派规则——对应 M3

**现状**：`IdeaStatus = pending | testing | verified | failed | skipped`。

**设计**：扩为

```
pending ──claim──▶ testing ──┬─▶ verified        （走通，产出 fact/flag）
                             ├─▶ failed          （已排除，写清排除路径；终态）
                             ├─▶ exhausted       （预算/超时掐断，有部分写回）
                             ├─▶ blocked         （基础设施/模型故障，未真正探成）
                             └─▶ stopped         （人工/调度停止）
exhausted ──重派──▶ testing（attempt+1；attempt ≥ max_attempts → failed）
blocked   ──退避重试──▶ pending（最多 1 次；再失败 → failed，附"外部故障"标记）
stopped   ──人工恢复──▶ pending
```

关键点：**`exhausted` 与 `blocked` 都会自动回到调度池**，而不是直接判死。这直接避免了"一次网络抖动/一次预算掐断 = 丢一条路线"。

**Policy 新增规则**（仍然零 LLM，全部可穷举单测）：

| 规则 | 条件 | 动作 |
|---|---|---|
| R6a 续派 | 存在 `exhausted` 且 `attempt < max_attempts` | `SpawnExplore`（交接含"接着上次进度"+ trace 摘要） |
| R6b 重投 | 存在 `blocked` 且未重试过且距上次 ≥ 退避窗 | `SpawnExplore`（交接注明"上次为外部故障，直接重跑"） |
| R1c 深度优先 | 有 `ready` 的 Idea，其 `parent_ids` 含刚 `verified` 的 Idea/Todo | 优先派它（把"打穿"变成默认，而不是平铺覆盖） |
| R1d 同资产限流 | 同 `asset` 的 running 已有 ≥2 | 该 asset 的 ready 降权（避免 4 个 Solver 撞同一入口） |
| R7 必产地板 | 目标未达成 + 无 open/running + 有 `exhausted/blocked` 已耗尽重试 | **强制** `SpawnReason`（而不是等终止评估器） |

**终止门修正（最重要的一条）**：`TerminationEvaluator._graph_settled()` 现在只要 `open_ideas` 为空就判 `EXHAUSTED`。改为：

```python
settled = (
    advanced > 0
    and not open_ideas
    and running_count == 0
    and not retryable_ideas          # 新增：exhausted(attempt<max) / blocked(可重试)
    and (facts_count + hints_count) == last_settled_fingerprint  # 新增：自上次判定无新增认知
)
```

即：**"没有方向"和"没有新认知"必须同时成立**，才算真的枯竭。

**改动点**：`state/ideas.py`、`orchestrator/policy.py`、`orchestrator/termination.py`、`orchestrator/dispatcher.py`（快照装配）、前端统计映射（`exhausted/blocked` 在 UI 上并入"未成功"分组，避免大改）。

**验收**：
- 场景：solver 被预算掐断 → 下一 tick 必须重派同方向（断言 dispatcher action 序列）；
- 场景：连续 3 次 `blocked` → 不再重试，转 `failed`，且不因为"无 open idea"在第一次就终止；
- 场景：所有方向 `failed` 且无新增 fact → 允许 `EXHAUSTED`（不能把终止门改死，否则会跑满时间预算）。

---

### 3.4 触发式调度（去掉纯轮询的迟钝）——对应 M4 的唤醒面

**现状**：`Dispatcher.run()` 固定 `interval_seconds=10` 轮询；solver 结束到下一轮派发平均要等 5s，且 finding 无法即时改变方向。

**设计**（改动很小，收益直接）：

1. `SolverPool` 在 run 结束/关键写回时 `emit` 一个内部事件，`Dispatcher` 持有 `asyncio.Event`；
2. `run()` 改为 `wait_for(self._wake.wait(), timeout=interval)`：有事件立即醒，无事件按 `interval` 兜底；
3. `debounce`：醒来后再等 300–800ms 合并突发（多个 solver 同时结束），与 ARTEX 的 800ms 同构；
4. **心跳分支**：若本次是被 timeout 唤醒（无事件），且 `ready_pending_ideas` 为空、`running==0`，走 R7 必产地板。

**改动点**：`orchestrator/dispatcher.py`（`run` 循环 + `_wake`）、`orchestrator/solver_pool.py`（结束回调）、`config.py: DispatcherConfig.debounce_ms`。

**验收**：单测用假时钟断言"事件到达后 <1s 决策一次"、"无事件时按 interval 决策"、"突发 3 个事件只产生 1 次派发"。

---

### 3.5 运行中纠偏（steer）——对应 M5

**现状**：`ObserverDetector` 能识别重复/停滞，但只能 `add_reminder()` 给同一 Solver 提个醒——**它不会改变方向**；要换方向只能 `request_stop()`，已消耗的上下文全废。

**设计**：把"提醒"升级为"可执行的方向修正"，仍是确定性触发：

| 触发条件（规则） | 注入内容 | 注入点 |
|---|---|---|
| observer 判定重复 ≥3 次同一命令 | "同一命令已重复 3 次，本轮禁止再执行；改为：换编码/换注入点/换参数位置，或写回失败结论" | 下一轮安全点 |
| 该 Solver 认领 Idea 的 `depends_on` 中有 fact 被新 memory 推翻 | "前置假设 <fact> 已被 <新 fact> 推翻，当前方向可能不成立；先验证新前提再继续" | 下一轮安全点 |
| 新 hint 与该 Idea 的 `asset` 相关 | "人类新提示：<hint>，与你的方向直接相关，优先验证" | 下一轮安全点 |
| 软超时但仍有产出 | 已有：效率提醒 | 保持 |

实现上复用现有 `steering` 通道：给 Solver 的 conversation 投递一条 **system 优先级**消息（不是 user），在 `loop.py` 的 `_inject_steering` 之前插入一个 `ctx.services["steer"]` 队列。注意区分：**用户 steering 走 user 消息**，**系统纠偏走 system 消息**，避免模型把系统纠偏当成人在下指令。

**改动点**：`orchestrator/solver_pool.py`（`add_reminder` → `steer()`）、`agent/loop.py`（安全点消费 system 队列）、`observer/detector.py`（输出"建议动作"而不只是"提醒文本"）。

**验收**：构造"连续 3 次同一 curl"的 run，断言第 4 轮上下文中出现纠偏 system 消息且模型换了命令；断言纠偏不改变 `idea` 状态。

---

### 3.6 写回纪律与证据保真——对应 M6

**Prompt 层**（`agents/worker.md`）：

- 每条结论标 `observed`（我实际看到）或 `inferred`（据现象推断），推断项**不得**驱动 `verified`；
- 一个方向**默认只写一条 fact**，其余并进 `body`；只有"彼此独立、无法归并"才分条；
- **只写增量**：不要换个措辞重记已有结论；
- 明确禁止：把"版本号匹配到 CVE""参数看起来可注入""补丁 diff 推断"当成已确认漏洞——这类只能记 `inferred` fact；
- 收尾前把"已排除路径 + 证据"写进 `failed` 的 `evidence_summary`（这条已有，要加强到"缺证据的 failed 视为无效"）。

**Schema 层**：

- `memory` 增加 `confidence`（observed/inferred）与 `evidence`（一行：命令 + 最关键的一两行输出）两个可选列；
- 渲染器（`state/renderer.py`）在 fact 行前缀 `[观测]/[推断]`；
- 压缩（`agent/context.py`）时**pin 住**：所有 fact/evidence 的 `summary`、最近 5 条工具结果的 `evidence` 行、未完成的 Idea 契约——其余才允许摘要化。

**为什么这条影响成功率**：模型在长 run 后段会忘掉"哪条是看到的、哪条是猜的"，于是基于猜测继续利用，最终产出一个漂亮的假结论。ARTEX 用 `confidence` 强约束这一点，这是它 finding 质量高的主要原因之一。

**改动点**：`agents/worker.md`、`storage/migrations/013_memory_confidence.sql`、`state/memory.py`、`state/renderer.py`、`agent/context.py`、`tools/builtin/memory_tools.py`。

**验收**：用固定脚本模拟"模型想写 inferred 为 verified"，断言被 schema 层拒绝或降级；压缩前后 fact 数量与 evidence 行不丢失（快照对比测试）。

---

### 3.7 效率项（P1/P2，不影响成功率但影响单位成本）

| 项 | 现状 | 改法 | 预期 |
|---|---|---|---|
| 工具结果上限 | 12 000 字节落盘 + head/pointer（`tools/execution_service.py:431`） | 提到 30 000（对齐 ARTEX），并新增 `read_output(path, offset, limit)` 分页工具 | 减少"截断→重复跑一遍命令"，预计工具调用数 −10~20% |
| 只读工具并发 | `for tool_call in response.tool_calls:` 串行（`agent/loop.py:587`），`max_concurrent_tools=8` 未生效 | 仅对**只读白名单**（`bash_readonly`/`read_file`/`grep`/`glob`/`curl GET`）并发；写类与 HITL 审查保持串行；结果按 `tool_call_id` 顺序回填 | 侦察阶段墙钟 −30~50% |
| 账本膨胀 | Memory 无限增长，渲染器按 top-N 取 | 确定性折叠：同一 `asset` 下超过 30 条且 7 天未引用的 fact 折叠为"该资产 N 条结论（点击展开）"；不做 LLM digest（成本/收益不划算） | renderer token 平稳 |
| 知识库 | `knowledge.enabled=False` | 先只对 `writeup` 与 `bootstrap` 开启（`skills/` 语料），验证命中率再全量 | 开局方向质量提升 |

---

## 4. 实施顺序（按"成功率收益 / 改动风险"排序）

### P0 —— 一轮迭代，全部带开关，解决"丢题"

| 序 | 工作项 | 主要文件 | 开关 | 依赖 |
|---|---|---|---|---|
| 1 | 终态语义扩展 + 终止门修正 | `state/ideas.py`、`orchestrator/termination.py` | `solver.terminal_states_v2` | — |
| 2 | 预算对象 + 主线→结算切换 | `agent/budget.py`(新)、`agent/loop.py`、`solver_pool.py` | `solver.settlement_v2` | 1 |
| 3 | 意图契约 v2 + 确定性去重 | `state/ideas.py`、`tools/builtin/idea_tools.py`、`policy.py` | `state_v2.intent_contract` | 1 |
| 4 | Policy R6/R1c/R1d/R7 | `orchestrator/policy.py` | `dispatcher.rules_v2` | 1,3 |
| 5 | 收尾词按原因分流 + 写回计数判据 | `solver_pool.py` | 随 2 | 2 |

> P0 完成后的可观测变化：不再出现"跑 8 分钟就 EXHAUSTED 但只探了 2 个方向"；预算掐断的路线会自动续派；同一方向不会被 3 个 Solver 重复做。

### P1 —— 提效与质量控制（v13，**已实施**）

6. ✅ 触发式调度 + debounce（消除 5s 平均空转）
7. ✅ steer 纠偏（重复命令 / 前提推翻 / 新 hint）
8. ✅ 写回纪律 + confidence/evidence + 压缩 pin
9. ✅ 工具结果 30KB + 只读并发（`read_output` 未新增：`read_file(offset,limit)` 已等价）

### P2 —— 上限提升（v14/v15，**已实施**）

10. ✅ finding 即时唤醒（`dispatcher.ledger_wake_min_seconds`）
11. ✅ 目标量化验收（`termination.quantified_goal`：多 flag 题拿够目标数才判 SUCCESS）
12. ✅ 经验自举（`dispatcher.lesson_reuse`：确定性提炼 + 按题型严格匹配注入 bootstrap）
13. ✅ 账本取样折叠（`state_v2.renderer.diversify_memories`：按来源方向轮转）

### 明确不做

- 不引入 LLM Planner 取代 `Policy`（会失去可审计/可回放，且成本翻倍）；
- 不做无差别工具并发（HITL 顺序与副作用一致性会破）；
- 不做 LLM 冷图摘要（题目规模下成本 > 收益）；
- 不重写为"planner/worker/command/writeup"四角色（我们的对话入口需要单代理可解释性）。

---

## 5. 度量与验收

**成功率指标**（主）

| 指标 | 定义 | 基线采集方式 |
|---|---|---|
| Solve Rate | 判 SUCCESS 的题数 / 总题数 | 现有 `challenge_sessions.verdict` |
| 提前终止率 | `EXHAUSTED` 但 `facts_count` 增长已停滞 < 2 次的题占比 | 新增 session meta |
| 掐断回收率 | `exhausted` 后重派并最终 `verified` 的比例 | 新增 idea 事件流 |
| 假结论率 | `inferred` 被当作 `verified` 的人工抽检比例 | 抽检 20 条 |
| 重复侦察率 | 归一化相似度 ≥0.85 的 Idea 对数 / 总 Idea 数 | 离线脚本 |

**效率指标**（次）

| 指标 | 目标方向 |
|---|---|
| 首条 fact 时间（TTFP） | −30% |
| 每题 token | −20~35% |
| 每题工具调用数 | −10~20% |
| Solver 结束 → 下一轮派发延迟 | 10s 平均 → <1.5s |
| 预算命中时的写回率（≥1 条 memory） | ≥80% |

> 上述百分比是**基于机制收益的估算区间**，不是实测；上线前必须先用现有 20 题跑基线，再 A/B。

**回归保障**：现有 106 个测试保持全绿；新增测试至少覆盖：

- `test_budget_phase.py`：`phase()` 穷举表；
- `test_terminal_states.py`：状态转换真值表 + 终止门反例（掐断不得终止）；
- `test_intent_contract.py`：去重阈值、缺字段拒绝、旧数据兼容；
- `test_settlement.py`：掐断→结算→写回→续派全链路（假模型）；
- `test_policy_rules_v2.py`：R6/R1c/R1d/R7 逐条真值表；
- `test_dispatcher_wake.py`：事件唤醒与 debounce。

---

## 6. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 状态机扩展波及统计/前端 | UI 显示错乱 | 新增状态在 DTO 层映射到旧分组；迁移脚本幂等 |
| 结算阶段与硬超时打架 | 结算被腰斩 | 硬超时后置到"结算预算 + 30s"；结算期工具收缩后单轮很快 |
| 去重阈值过严 | 有价值的新方向被拦 | 阈值可配（默认 0.85）；被拦时返回"改为复核"提示，不静默吞掉 |
| 终止门放宽过头 | 跑满时间预算 | 保留"时间预算"硬终止；并要求"连续 2 次无新增认知"才允许 EXHAUSTED |
| 只读并发导致输出乱序 | 模型误读 | 按 `tool_call_id` 顺序回填；事件流仍逐条 emit |
| steer 注入被模型当用户指令 | 语义混乱 | 系统纠偏走 system 消息并带 `[系统纠偏]` 前缀 |

---

## 7. 一句话总结

> 我们的骨架（确定性控制面 + 账本 + 池化 Solver）已经比 ARTEX 更适合工程化；
> 差的不是"更聪明的规划器"，而是**把"意图—预算—结算—终态—重派"这条链路补成闭环**。
> P0 的四项做完，预计能把"明明还能救却提前判死"的题目捞回来一大截；P1 才轮到吞吐与成本。

---

## 8. P0 实施记录（已完成）

> 本轮只动 P0 五项，全部带独立开关，关掉即完全退回 v11 行为（可秒级回滚）。
> 测试：`190 passed`（基线 106 + 新增 84），新增 5 个测试文件。

### 8.1 改动清单

| P0 项 | 落点 | 开关 |
|---|---|---|
| 1 终态语义 + 终止门 | `state/ideas.py`（`EXHAUSTED/BLOCKED/STOPPED`、`RETRYABLE_STATUSES`、`status_for_outcome`、`attempt/last_outcome`）、`orchestrator/termination.py`（认知指纹 + 连续确认）、`orchestrator/policy.py`（`IdeaView.attempt/max_attempts/last_outcome`、`retryable_ideas`） | `solver.terminal_states_v2`、`termination.settled_confirmations` |
| 2 预算对象 + 结算 | 新增 `agent/budget.py`（`AgentBudget.phase()` 纯函数）、`agent/loop.py`（两段式循环 + `SETTLEMENT_NOTICE` + 工具收缩）、`orchestrator/solver_pool.py`（`_settlement_kwargs`、`_task_remaining_seconds`） | `solver.settlement_v2`、`solver.settlement_turns` |
| 3 意图契约 v2 + 去重 | `state/ideas.py`（`upsert_contract`、`UpsertResult`、相似度判重、`_asset_compatible`）、`tools/builtin/idea_tools.py`、`tools/builtin/__init__.py`（schema）、`orchestrator/dispatcher.py`（`HANDOFF_TEMPLATES` 契约回填）、`agents/worker.md` | `state_v2.intent_contract`、`intent_contract_strict`、`dedupe_threshold`、`dedupe_review_threshold` |
| 4 Policy 新规则 | `orchestrator/policy.py`（R1c/R1d/R6a/R6b/R7）、`orchestrator/dispatcher.py`（重派交接包、认领走状态机） | `dispatcher.rules_v2`、`asset_parallel_limit`、`floor_max_attempts`、`solver.retry_max_attempts`、`solver.retry_backoff_seconds` |
| 5 收尾词分流 + 写回判据 | `orchestrator/solver_pool.py`（`conclude_kind()` / `build_conclude_instruction()` / `CONCLUDE_BY_KIND`）、`_finalize_idea()` 按原因分流 | 随 `solver.settlement_v2` |

### 8.2 顺手修掉的三个真实缺陷

1. **Idea 永远停在 `testing`（导致挑战永不终止）**：模型收尾时忘了 `idea_transition`，
   `open_ideas` 非空 → 终止门永不触发 → 只能等 TIMEUP。现在 `_finalize_idea()` 在收尾后
   按原因补一个确定性终态（`exhausted/blocked/stopped`），不会再悬空。
2. **续约绕过状态机**：`_renew_lease()` 原来复用了 `update_status(..., "testing")`，
   会把未认领的 Idea 偷改成 `testing`，并跳过 `attempt` 计数（重派预算算不准）。
   改为新增的 `IdeaRepo.touch_claim()`：只刷租约，不碰状态。
3. **并发满时认领成功但没派发**：`_spawn_explore()` 先认领后派发，容量不足时 Idea 卡在
   `testing` 无人执行。现在先查容量再认领。

### 8.3 怎么验证收益（不需要真跑模型）

```bash
python -m pytest tests/test_terminal_states.py tests/test_policy_rules_v2.py \
                 tests/test_settlement.py tests/test_intent_contract.py \
                 tests/test_cutoff_recovery.py -q      # 84 项，全绿
python -m pytest -q                                    # 190 项全量回归
```

关键断言（对应"丢题"链路）：

- `test_budget_cut_becomes_exhausted_and_is_redispatched`：`status=exhausted` →
  Idea 变 `exhausted` → 下一 tick `SpawnExplore(retry=True)`（**不是**判图静止）；
- `test_budget_cut_idea_does_not_terminate`：可重派方向存在时连续 5 次评估都不得终止；
- `test_r6a_does_not_preempt_ready_pending`：广度优先，不因续派而饿死新方向；
- `test_many_rephrasings_collapse_to_one`：4 种同义措辞只落 1 条方向。

### 8.4 仍未做（P0/P1/P2 已全部完成；后续可选项见 §10.6）

> 三项机制骨架均已落地，剩余的是"用真实题目校准参数"这件事，而不是再补机制。

### 8.5 上线注意

- **基线**：本轮收益仍只有机制推定，没有 A/B 数据；建议先用 20 题跑基线，再开
  `rules_v2`/`settlement_v2` 对比"提前终止率"和"掐断回收率"。
- **契约严格模式**：`intent_contract_strict=true` 时，模型漏写
  `hypothesis/verify_method/expected_evidence` 会被拒一次（工具返回明确补全指引）。
  如果实测发现它显著拖慢开局，把该项设为 `false`（只提示不拒绝），其余机制不受影响。
- **默认值**：所有 v12 开关在 `config.py` 里默认 `true`；旧 `config.yaml` 无需改动即可生效，
  需要回滚时只改对应开关（不需要改代码）。


---

## 9. P1 实施记录（v13，已完成）

> 四项全部落地，同样每项独立开关；默认开启，关掉即退回 v12 行为。测试 **217 passed / 0 failed**
>（P0 后 190 + P1 新增 27）。

### 9.1 触发式调度（`dispatcher.trigger_on_solver_done` / `debounce_ms`）

- `SolverPool.attach_wake()` + `_collect()` 里唤醒：**无论正常结束 / 取消 / 异常**都 set——
  那一刻槽位与账本都已变化，继续等满 interval 只是空转。
- `Dispatcher._idle()`：事件优先 → `debounce` 合并突发 → `interval` 兜底心跳。
  实测派发延迟从「平均 interval/2 = 5s」降到「<1s」。
- 突发合并是必要的：4 个 Solver 同时结束时若逐个唤醒，会对着同一份快照连算 4 轮
  （其中 3 轮必然 `Wait`），既浪费又会在事件流里刷噪音。

### 9.2 steer 纠偏（`observer.steer_actions`，D1/D2/D3 + 新增 D5）

- **提醒 vs 纠偏分通道**：提醒走「可忽略参考」，纠偏走「本轮必须执行」（system 级），
  且纠偏有独立配额（`steer_max_per_solver=3`）、同文去重、**不改 Idea 状态**
  ——方向死没死由模型自己用 `idea_transition` 判，控制面不替它下结论。
- 各规则都升级为「可执行动作」（换编码 / 换注入点 / 换验证方式 / 收尾），而不是「别重复了」。
- **D5（新增）**：黑板增量里出现与本方向高度相似的 failure → 「别人已经排除了这条路」。
  这是 4 个 Solver 并行时最贵的浪费（同一入口被反复侦察）。
- 判据：`semantic_overlap = max(difflib 相似度, 字符 2-gram containment)`。
  只靠 difflib 不够——「同一句话后面追加解释」会把分母拉大，实测同义复述只到 0.66；
  containment 以较短方为分母，同义复述可达 0.65，无关文本 0.12。阈值 0.62。

### 9.3 写回纪律（迁移 12：`memories.confidence` / `memories.evidence`）

- `memory_write` 增 `confidence`(observed|inferred) 与 `evidence`（命令 + 关键输出一行）。
- 渲染时**只给 inferred 加标记**（`（推断，未观测）`）：observed 保持原格式，
  避免历史输出与前端/测试漂移——这条很重要，否则每次格式微调都要改一圈断言。
- **verified 闸门**：`idea_transition(verified)` 在「有相关记录但全是 inferred」时拒绝，
  并提示补一条带 evidence 的 observed。没有相关记录则不额外加码（`evidence_summary` 已必填）。
- **压缩 pin**：`compress_messages(pins=...)` 把「已确认事实（原文+证据）／已排除路径／
  未完成方向契约」原样留在压缩后的 system 头里。根因是摘要会把
  「参数走预编译、无回显」压成「注入疑似不可用」，精度一丢就会重跑一遍。

### 9.4 效率项（`agent.max_tool_result_bytes` / `parallel_readonly_tools`）

- 结果上限 12KB → **30KB**（`guard.DEFAULT_MAX_RESULT_BYTES` 同步），落盘提示继续指向
  `read_file(offset, limit)` 分页——没有新增 `read_output` 工具：`read_file` 已支持行分页，
  多一个等价工具只会增加模型的选择成本。
- **只读并发**：同一轮**连续**的只读工具（`read_file/list_dir/glob/grep/blackboard_*/trace_search/
  todo_query/coverage_query/tool_search/challenge_info`）用 `asyncio.gather` 并发，
  结果按**发起顺序**回填（`tool_call_id` 一一对应，乱序会让模型张冠李戴）。
  写账本类、子进程类、可能触发 HITL 的 `bash_readonly` 一律串行——并发弹多个审批比串行更糟。
- 并发受既有 `max_concurrent_tools` 信号量约束，不额外引入并发源。

### 9.5 P1 顺带修掉的两个真缺陷

1. **`_idle` 的事件丢失窗口**：旧写法 `wait_for(...)` 之后才 `clear()`，若在决策阶段
   （execute 里刚 spawn 完）有 Solver 结束并 set，会立刻被下一轮 wait 命中——这是对的；
   但 debounce 窗内的事件若不清，会导致「一次状态变化被算两轮」。现在唤醒后立即 clear，
   debounce 结束再 clear 一次（合并窗内的事件由下一轮 snapshot 覆盖，信息不丢）。
2. **`verified` 无证据也能过**：P0 只校验 `evidence_summary` 非空（一句话就行），
   P1 之后才有「只有推断 → 拒绝」的硬闸门。没有这个，写回纪律只是提示词，不是约束。

### 9.6 回滚方式

| 关掉什么 | 回到的行为 |
|---|---|
| `dispatcher.trigger_on_solver_done=false` | 纯 interval 轮询（与 v12 一致） |
| `dispatcher.debounce_ms=0` | 事件唤醒但不合并突发 |
| `observer.steer_actions=false` | 只发提醒，不改做法（v12 行为） |
| `agent.parallel_readonly_tools=false` | 全部工具串行 |
| `agent.max_tool_result_bytes=12000` | 旧落盘阈值 |

`confidence/evidence` 两列是纯增量列，旧库升级后既有记录为 `observed`/空，
即使不回滚迁移也不会影响运行。

---

## 10. P2 实施记录（v14/v15，已完成）

> 测试 **255 passed / 0 failed**（P1 后 217 + P2 新增 38，5 个新测试文件：
> test_ledger_wake / test_goal_verification / test_memory_diversify / test_lessons，
> 以及 P1 期间建立的 test_readonly_parallel 等）。

### 10.1 finding 即时唤醒（`dispatcher.ledger_wake_min_seconds`）

- 写入路径不需要知道 Dispatcher：`_spawn` 把 `services={"ledger_wake": partial(self.wake_ledger, challenge_id)}`
  注入 Solver，`memory_write(fact/evidence)` 与 `idea_transition(verified)` 调它。
- **只在新结论上触发**：`failure`/`note` 不唤醒——它们不改变"哪些方向可派发"，
  唤醒了也只是多跑一轮 snapshot（5~6 次 DB 查询）。
- **必须节流**（默认 3s）：一次 run 里连续写 5 条 fact，若每次都唤醒会把控制回路打成忙循环。
  窗口内的写入不唤醒也没关系——下一次决策一定会读到最新快照。

### 10.2 目标量化验收（`termination.quantified_goal`）

之前 `flag_verified = any(validated)`：**只要交出一个 flag 就归档**。多 flag 场景
（多阶段渗透 / 多容器 / AWD）因此被"提前宣布成功"直接吃掉成功率。

- `orchestrator/goal.py`：`parse_required_flags()` 解析优先级 = `meta.requiredFlags` >
  描述文本正则（"共 2 个 flag" / "3 flags" / "flag ×4"）> 1；上限 32 防误匹配。
- `goal.satisfied` 取代 `any(validated)`；**默认 N=1 时行为与旧版完全一致**。
- 交接包在多 flag 题上追加"本题需要 N 个 flag，已取得 M 个，只拿到一部分不要宣布完成"。

### 10.3 账本取样折叠（`state_v2.renderer.diversify_memories`）

方案里写的是"超过 30 条折叠成一行"。实现时做了修正：渲染本来就只取 top-N（默认 6），
token 是平稳的，真正的损失是**信息密度**——同一入口被反复确认出 5~6 条琐碎事实，
按"最近优先"取 6 条，Worker 就只看到一个方向。

所以落地为 `diversify_by_source()`：按 `fromIdeaId` 轮转取样，让 6 条覆盖尽量多的方向；
无来源的全局结论（bootstrap 阶段的技术栈/可达性）优先全保留。同方向内部仍是时间倒序。

### 10.4 经验自举（`dispatcher.lesson_reuse`，迁移 13）

- **结束**：`extract_lessons()` 确定性提炼三类（不调 LLM）——
  `path`（verified 链 = 实际走通的顺序）、`fact`（**只收带 evidence 的 observed**）、
  `excluded`（failure 清单）。同一题只写一次（幂等）。
- **开局**：只有 `bootstrap` 注入，且必须 category 相同 + 指纹覆盖率 ≥ 0.3；
  措辞强制包含"这些是**别的题目**的结论，不是本题事实，必须重新验证"。
  跨题经验被当成既成事实，比没有经验更危险——这条措辞是功能的一部分，不是客套。
- 匹配用字符 2-gram containment（题目卡文本短、术语密集，2-gram 区分度足够且完全确定性）。

### 10.5 三处实现取舍（与方案的偏差及原因）

| 方案写法 | 实际做法 | 原因 |
|---|---|---|
| 新增 `read_output` 工具 | 复用 `read_file(offset, limit)` | 已有等价能力，多一个工具只增加模型选择成本 |
| 账本超 30 条折叠成一行 | 按来源方向轮转 + 无来源优先 | 渲染已是 top-N，token 不是瓶颈，信息密度才是 |
| 经验写入 skill / 知识库 | 独立 `challenge_lessons` 表 | `knowledge.enabled` 仍未启用，写进无人检索的通道等于没写 |

### 10.6 后续可选项（v16/v17 已处理 1、3；2、4 仍开放）

1. ✅ **启用 `knowledge`**（v16，见 §11.1）；
2. **主观验收**：题目要求"覆盖度 X%"这类目标仍未量化（只做了 flag 计数）——**故意不做**，
   原因见 §11.3；
3. ✅ **参数校准的前提**：新增离线评估工具（v17，见 §11.2），让口径可测；
4. **`exhausted/blocked` 的前端分组**：目前并入"未成功"，统计口径待产品确认。

### 10.7 回滚方式（P2 部分）

| 关掉什么 | 回到的行为 |
|---|---|
| `dispatcher.ledger_wake_min_seconds=0` | 只在 Solver 结束时唤醒 |
| `termination.quantified_goal=false` | 任意一个已验证 flag 即判成功 |
| `state_v2.renderer.diversify_memories=false` | Memory 按最近 N 条取 |
| `dispatcher.lesson_reuse=false` | 不写也不读经验（迁移 13 的表可留空） |

---

## 11. v16/v17 实施记录（知识库 + 可测性）

> 测试 **270 passed / 0 failed**（P2 后 255 + 新增 15：test_knowledge_bootstrap 9 + test_evaluation 6）。

### 11.1 知识库启用（`knowledge.*`）

`knowledge.enabled` 从 `false` 改为 **默认 `true`**，并把"能检索"升级为"开局就给出方向"：

| 消费点 | 行为 |
|---|---|
| `search_knowledge_base` 工具 | Worker 卡住时主动检索（原有能力） |
| **bootstrap 预注入**（新增） | 按 `category + name + description` 检索，把 top 2 片段塞进交接包 |

预注入省掉的是一次完整往返（10~20 秒 + 一份工具结果的 token），首轮就能拿到方法论骨架。
措辞强制写明"**不是本题事实**，需在本题上验证"——方法论被当成事实依据，会让 Worker 跳过验证。

**顺带修掉三个可用性缺陷**（不修的话知识库开了也没用）：

1. **语料只有 1 份 writeup 方法论**：补 `web-triage-order` / `pwn-triage-order` /
   `crypto-recognition` / `forensics-misc-triage` 四份"分诊顺序"，全部是**判断顺序与判据**，
   不含可直接武器化的 payload——知识库的定位是"先查什么"，不是"抄什么"。
2. **索引标题全是 `SKILL`**：语料路径是 `<skill>/SKILL.md`，`path.stem` 全是 `SKILL`，
   注入到 prompt 里就是三条一模一样的「【SKILL】」，模型无法区分。
   改为 `extract_title()`：首个一级标题 > frontmatter `name` > 文件名。
3. **交接包预算 900 字符**：经验和知识注入会被直接截掉。默认值提到 **2400**，
   `handoff_max_chars` 在 `config.py` / `renderer.py` / 示例配置三处同步。

实测（5 份语料 / 15 个 chunk，BM25）：`栈溢出 偏移` → 二进制题分诊顺序；
`phar 反序列化上传` → Web 题分诊顺序；`padding oracle` → 密码题识别。标题可读、命中准确。

### 11.2 离线评估工具（`python -m ctfagent.evaluation`）

参数校准此前是空谈——没有口径就无从判断 `retry_max_attempts=2` 该调大还是调小。
新增只读评估模块，聚合四个口径：

```
python -m ctfagent.evaluation --db data/ctfagent.db --md report.md --json metrics.json
```

| 口径 | 定义 | 用来判断 |
|---|---|---|
| 提前终止嫌疑 | 判了 EXHAUSTED，但已收尾方向 ≤ 2 且无 verified | P0 是否真的减少了"丢题" |
| 掐断回收率 | 分母=曾被掐断/重投的方向（attempt≥2 或仍在 exhausted/blocked），分子=其中最终 verified | R6 续派是否真的生效 |
| 方向成功率 | verified / 全部已收尾方向 | 区分"探索广度不够"与"方法不对" |
| 单位题成本 | token 与耗时均值（会话→题目归因） | P1 提效项是否奏效 |

**实现中的口径修正**：初版把分母写成"当前 status=exhausted 的方向数"，结果掐断后被重派并
转 verified 的方向不计入分母，回收率会出现 >100% 的荒谬值。改为"曾被掐断过"后才自洽——
这类口径错误在报告里比没有报告更危险，所以把口径说明直接写进报告正文。

### 11.3 为什么"覆盖度目标"故意不做

方案里的"覆盖度 X%"有个自指缺陷：分母是**我们自己发现的资产数**。发现得越少，覆盖率高得越快，
于是"被判成功"恰恰奖励了侦察不足。要修得先引入"题目给定的目标资产数"（`meta.assetCount`），
否则这个指标会系统性地误导调度。在拿到可信分母之前，宁可不做。

### 11.4 回滚

| 关掉什么 | 回到的行为 |
|---|---|
| `knowledge.enabled=false` | 不注册检索工具、不预注入 |
| `knowledge.bootstrap_inject=false` | 工具可用，但开局不注入 |
| `state_v2.renderer.handoff_max_chars=900` | 交接包回到旧上限（经验/方法论会被截） |

评估工具是纯只读模块，不参与运行时，无需开关。
