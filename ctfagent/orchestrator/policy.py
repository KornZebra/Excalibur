"""调度策略：**全部确定性、零 LLM**，可穷举单测。

规则表（对应升级提示词 §5.3）::

    R1 有 pending Idea 且 running < max_concurrent_solvers 且距上次 spawn ≥ stability_window
       → SpawnExplore（认领：claim 该 Idea，status→testing）
    R2 无 pending/testing Idea 且 running==0 且已有 verified fact 但未拿到 flag
       → SpawnReason（输入=全量账本渲染，输出=新 Ideas 或宣布 Complete）
    R3 存在超过 soft_timeout 且无新 Memory 的 Solver → StopSolver（触发 conclude）
    R4 稳定性优先：仅因"出现了新 Idea"不停正在健康的 Solver；只在 R3/R5 条件下停
    R5 flag 已验证 / 时间预算耗尽 / 图静止 → 交给终止评估器（本模块不判终止）

v12 追加规则（``dispatcher.rules_v2=true`` 一次打开；关闭后行为与 v11 完全一致）::

    R1c 深度优先：候选的 parent_ids/depends_on 含"最近 verified"的锚点 → 优先派它
    R1d 同资产限流：同 asset 的在跑方向已达 asset_parallel_limit → 该候选降权
    R6a 续派：存在 exhausted 且 attempt < max_attempts → SpawnExplore(retry=True)
    R6b 重投：存在 blocked 且距上次结局 ≥ retry_backoff_seconds → SpawnExplore(retry=True)
    R7  必产地板：无 open、无 running、重派预算用尽 → 强制 SpawnReason（按题限次）

R3 的边界说明：**进程内**在跑的 Solver 由 :class:`~ctfagent.orchestrator.solver_pool.SolverRun`
自带的看门狗执行软/硬超时（协作式取消 + conclude）；本模块的 R3 负责 **DB 里登记为 running
但已不在进程池中**的僵尸行（进程重启/异常退出留下的），把它们收掉并补一条 failure Memory，
保证账本里不会长期挂着"看起来还在跑"的假状态。
"""

from __future__ import annotations

from ..state.clock import seconds_since as _seconds_since

from dataclasses import dataclass, field
from typing import Any

from ..config import AppConfig
from ..state.ideas import DEFAULT_MAX_ATTEMPTS, RETRYABLE_STATUSES

#: 可重派状态的字符串值（快照视图里只存字符串，避免 dataclass 依赖枚举）
RETRYABLE_STATUS_VALUES: frozenset[str] = frozenset(s.value for s in RETRYABLE_STATUSES)

__all__ = [
    "Action",
    "ChallengeSnapshot",
    "IdeaView",
    "Policy",
    "RETRYABLE_STATUS_VALUES",
    "SolverView",
    "SpawnBootstrap",
    "SpawnExplore",
    "SpawnReason",
    "StopSolver",
    "TodoView",
    "Wait",
    "dependency_blockers",
]


# ---------------------------------------------------------------------------
# 快照视图（Dispatcher 从 DB/进程池装配，Policy 只读）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class IdeaView:
    """一条 Idea 的调度视图。"""

    id: str
    text: str
    status: str
    claimed_by: str | None = None
    age_seconds: float = 0.0
    created_at: str = ""
    #: v11：前置依赖（idea: / todo: / fact:），只有全部满足才允许 R1 派发
    depends_on: tuple[str, ...] = ()
    #: v11：锚定的目标资产（端点/主机/文件）
    asset: str = ""
    #: v12：已尝试次数（首次派发即为 1）与重派上限（0 = 用配置默认值）
    attempt: int = 0
    max_attempts: int = 0
    #: v12：上次结局（exhausted/blocked/stopped/failed/verified）与一句话摘要
    last_outcome: str = ""
    last_outcome_summary: str = ""
    #: v12：血缘（由哪些 fact/idea 综合而来；R1c 深度优先的依据）
    parent_ids: tuple[str, ...] = ()
    #: v12：契约回填字段（意图契约 v2；缺省为空表示旧数据）
    hypothesis: str = ""
    verify_method: str = ""
    expected_evidence: str = ""

    @property
    def retryable(self) -> bool:
        return self.status in RETRYABLE_STATUS_VALUES


@dataclass(frozen=True)
class TodoView:
    """v11：按题持久的 todo 链节点（确定性调度依据之一）。"""

    id: str
    content: str
    status: str = "pending"
    depends_on: tuple[str, ...] = ()
    asset: str = ""
    idea_id: str = ""


@dataclass(frozen=True)
class SolverView:
    """一个 Solver 的调度视图。"""

    id: str
    task_type: str
    status: str
    idea_id: str | None = None
    elapsed_seconds: float = 0.0
    has_progress: bool = False
    #: 是否仍在当前进程的并发池中（False = 僵尸行）
    live: bool = True
    #: M1：认领租约到期时间（空 = 无租约，走旧 soft_timeout 启发式）
    claim_expires_at: str | None = None


@dataclass(frozen=True)
class ChallengeSnapshot:
    """控制回路每轮看到的完整状态（不可变，便于单测构造成字面量）。"""

    challenge_id: str
    target: str = ""
    ideas: list[IdeaView] = field(default_factory=list)
    solvers: list[SolverView] = field(default_factory=list)
    running_count: int = 0
    #: 已**派发**次数（含在跑的；用于"是否已开局/推进"判断）
    bootstraps_done: int = 0
    explores_done: int = 0
    reasons_done: int = 0
    #: 最近一次派发的任务类型（用于阻止 reason→reason 空转）
    last_task_type: str | None = None
    #: M4：上次成功 reason 时的图指纹 (memories 数, hints 数, 是否有 open ideas)
    reason_fingerprint: tuple[int, int, bool] | None = None
    facts_count: int = 0
    failures_count: int = 0
    hints_count: int = 0
    memories_count: int = 0
    #: v11：按题持久的 todo 链（只读取前 N 条，防止快照膨胀）
    todos: list[TodoView] = field(default_factory=list)
    #: v11：fact/evidence 摘要文本（判定 fact:<关键词> 依赖是否满足）
    fact_texts: tuple[str, ...] = ()
    #: v12：重派上限（0 = 用 DEFAULT_MAX_ATTEMPTS；由 Dispatcher 从配置注入）
    retry_max_attempts: int = 0
    #: v12：最近一次 verified 的 Idea/Todo id（R1c 深度优先的锚点）
    last_verified_id: str = ""
    flag_verified: bool = False
    #: v14：目标量化验收进度（多 flag 题目：拿够目标数才算成功）
    goal_have: int = 0
    goal_required: int = 1
    elapsed_seconds: float = 0.0
    time_budget_seconds: float = 0.0
    since_last_spawn_seconds: float | None = None
    stop_requested: bool = False
    scope_ok: bool = True
    scope_reason: str = ""

    # ---- 派生视图 ----
    @property
    def pending_ideas(self) -> list[IdeaView]:
        return [i for i in self.ideas if i.status == "pending"]

    @property
    def testing_ideas(self) -> list[IdeaView]:
        return [i for i in self.ideas if i.status == "testing"]

    @property
    def open_ideas(self) -> list[IdeaView]:
        return [i for i in self.ideas if i.status in {"pending", "testing"}]

    @property
    def retryable_ideas(self) -> list[IdeaView]:
        """v12：可重派且重派预算未用完的方向（exhausted / blocked / stopped）。"""
        return [i for i in self.ideas if i.retryable and self.retry_budget_left(i) > 0]

    def retry_budget_left(self, idea: IdeaView) -> int:
        """该方向还剩几次重派机会（0 = 不允许再派）。"""
        cap = int(idea.max_attempts or self.retry_max_attempts or DEFAULT_MAX_ATTEMPTS)
        return max(0, cap - int(idea.attempt or 0))

    @property
    def knowledge_fingerprint(self) -> tuple[int, int, int, int]:
        """认知指纹：facts / hints / memories / verified 方向数。

        终止判定用它来实现"没有新认知才算枯竭"——任一计数变化都说明这一轮仍在长知识。
        """
        verified = sum(1 for i in self.ideas if i.status == "verified")
        exhausted = sum(1 for i in self.ideas if i.status == "failed")
        return (self.facts_count, self.hints_count, self.memories_count, verified + exhausted)

    @property
    def has_verified_facts(self) -> bool:
        return self.facts_count > 0

    @property
    def ready_pending_ideas(self) -> list[IdeaView]:
        """v11：前置依赖全部满足、可以被 R1 安全派发的 pending Idea。"""
        return [i for i in self.pending_ideas if not dependency_blockers(i, self)]

    @property
    def blocked_pending_ideas(self) -> list[IdeaView]:
        """v11：因依赖未满足而暂时不可派发的 pending Idea。"""
        return [i for i in self.pending_ideas if dependency_blockers(i, self)]

    def to_dict(self) -> dict[str, Any]:
        return {
            "challengeId": self.challenge_id,
            "target": self.target,
            "ideas": [
                {
                    "id": i.id,
                    "text": i.text,
                    "status": i.status,
                    "claimedBy": i.claimed_by,
                    "ageSeconds": round(i.age_seconds, 1),
                    "dependsOn": list(i.depends_on),
                    "asset": i.asset,
                    "attempt": i.attempt,
                    "maxAttempts": i.max_attempts,
                    "lastOutcome": i.last_outcome,
                    "parentIds": list(i.parent_ids),
                }
                for i in self.ideas
            ],
            "todos": [
                {
                    "id": t.id,
                    "content": t.content,
                    "status": t.status,
                    "dependsOn": list(t.depends_on),
                    "asset": t.asset,
                }
                for t in self.todos
            ],
            "solvers": [
                {
                    "id": s.id,
                    "taskType": s.task_type,
                    "status": s.status,
                    "ideaId": s.idea_id,
                    "elapsedSeconds": round(s.elapsed_seconds, 1),
                    "hasProgress": s.has_progress,
                    "live": s.live,
                }
                for s in self.solvers
            ],
            "runningCount": self.running_count,
            "bootstrapsDone": self.bootstraps_done,
            "exploresDone": self.explores_done,
            "reasonsDone": self.reasons_done,
            "lastTaskType": self.last_task_type,
            "factsCount": self.facts_count,
            "failuresCount": self.failures_count,
            "hintsCount": self.hints_count,
            "flagVerified": self.flag_verified,
            "goal": {"have": self.goal_have, "required": self.goal_required},
            "elapsedSeconds": round(self.elapsed_seconds, 1),
            "timeBudgetSeconds": round(self.time_budget_seconds, 1),
            "stopRequested": self.stop_requested,
            "scopeOk": self.scope_ok,
            "scopeReason": self.scope_reason,
        }


# ---------------------------------------------------------------------------
# 依赖判定（纯函数：无 IO、无时钟、无 LLM）
# ---------------------------------------------------------------------------
def dependency_blockers(idea: IdeaView, snapshot: ChallengeSnapshot) -> list[str]:
    """返回 Idea 尚未满足的前置条件；空列表 = 可以派发。

    语义（与 :func:`ctfagent.state.ideas.normalize_dependencies` 对齐）：

    - ``idea:<id>``：前置方向 ``verified`` 才算满足；``failed/skipped`` 为死结，
      需要 reason 重新规划而不是继续并行派发依赖它的方向；
    - ``todo:<id>``：前置 todo 必须 ``completed``；
    - ``fact:<关键词>``：fact/evidence Memory 摘要中出现该关键词才算满足。

    自引用直接忽略（兼容旧数据，防止误判死结）。
    """
    blockers: list[str] = []
    ideas_by_id = {i.id: i for i in snapshot.ideas}
    todos_by_id = {t.id: t for t in snapshot.todos}
    fact_texts = [text.lower() for text in snapshot.fact_texts if text]

    for raw in idea.depends_on:
        dep = str(raw or "").strip()
        if not dep:
            continue
        head, sep, value = dep.partition(":")
        kind = head.lower() if sep else "idea"
        if kind == "idea" or not sep:
            target_id = value.strip() if sep else dep
            if not target_id or target_id == idea.id:
                continue
            target = ideas_by_id.get(target_id)
            if target is None:
                blockers.append(f"前置方向 {target_id} 不存在")
            elif target.status == "verified":
                continue
            elif target.status in {"failed", "skipped"}:
                blockers.append(f"死结：前置方向 {target_id} 已 {target.status}")
            else:
                blockers.append(f"前置方向 {target_id} 尚未验证（{target.status}）")
        elif kind == "todo":
            todo_id = value.strip()
            todo = todos_by_id.get(todo_id)
            if todo is None:
                blockers.append(f"前置 todo {todo_id} 不存在")
            elif todo.status == "completed":
                continue
            else:
                blockers.append(f"前置 todo {todo_id} 未完成（{todo.status}）")
        elif kind == "fact":
            keyword = value.strip().lower()
            if not keyword:
                continue
            if any(keyword in text for text in fact_texts):
                continue
            blockers.append(f"前置事实未出现：{value.strip()}")
    return blockers


# ---------------------------------------------------------------------------
# 动作
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SpawnBootstrap:
    """派发一次 bootstrap（开局侦察 + 产出初始 Idea）。"""

    reason: str = ""


@dataclass(frozen=True)
class SpawnExplore:
    """派发一次 explore（认领指定 pending/可重派 Idea）。"""

    idea_id: str = ""
    idea_text: str = ""
    reason: str = ""
    #: v12：是否为"续派/重投"（交接包要带上次进度，而不是从头再来）
    retry: bool = False
    #: v12：上次结局（exhausted/blocked/stopped）与摘要，用于交接包
    prior_outcome: str = ""
    prior_summary: str = ""


@dataclass(frozen=True)
class SpawnReason:
    """派发一次 reason（对全量账本做归纳，产出新 Idea 或宣布收敛）。"""

    reason: str = ""


@dataclass(frozen=True)
class StopSolver:
    """停止一个 Solver（触发其 conclude）。"""

    solver_run_id: str = ""
    why: str = ""


@dataclass(frozen=True)
class Wait:
    """本轮不动作。"""

    reason: str = ""


Action = SpawnBootstrap | SpawnExplore | SpawnReason | StopSolver | Wait


# ---------------------------------------------------------------------------
class Policy:
    """规则驱动的调度策略（无 IO、无随机、无时钟）。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        #: R7 必产地板的已触发次数（按题；只影响"还能不能再兜底"，不影响别处决策）
        self._floor_used: dict[str, int] = {}

    # ------------------------------------------------------------------
    @property
    def max_concurrent(self) -> int:
        return max(1, int(self.config.dispatcher.max_concurrent_solvers))

    @property
    def stability_window(self) -> float:
        return max(0.0, float(self.config.dispatcher.stability_window_seconds))

    @property
    def soft_timeout(self) -> float:
        return max(0.0, float(self.config.solver.soft_timeout_minutes) * 60)

    @property
    def rules_v2(self) -> bool:
        """v12 规则开关（关闭后完全退回 v11 行为，可秒级回滚）。"""
        return bool(getattr(self.config.dispatcher, "rules_v2", False))

    @property
    def retry_backoff(self) -> float:
        return max(0.0, float(getattr(self.config.solver, "retry_backoff_seconds", 120) or 0))

    @property
    def asset_parallel_limit(self) -> int:
        return max(1, int(getattr(self.config.dispatcher, "asset_parallel_limit", 2) or 2))

    def decide(self, snapshot: ChallengeSnapshot) -> Action:
        """按 R3 → R1 → bootstrap → R2 的优先级给出本轮动作。"""
        # R3：先收僵尸 Solver（安全优先，避免并发额度被无效占用）
        if stale := self._stale_solver(snapshot):
            return stale

        if snapshot.stop_requested:
            return Wait(reason="已收到停止请求，等待终止评估器收尾")

        if not snapshot.scope_ok:
            return Wait(reason=f"目标范围校验未通过：{snapshot.scope_reason}")

        capacity_ok = snapshot.running_count < self.max_concurrent
        stability_ok = self._stability_ok(snapshot)

        # R1：认领一条**依赖已满足**的 pending Idea（v11：串行链不被并行打乱）
        ready = snapshot.ready_pending_ideas
        if ready and capacity_ok and stability_ok:
            idea = self._pick_idea(ready, snapshot)
            reason = f"R1 认领 pending Idea（已等待 {idea.age_seconds:.0f}s）"
            if idea.depends_on:
                reason += f"；依赖已满足 {','.join(idea.depends_on)}"
            if self.rules_v2 and self._is_depth_preferred(idea, snapshot):
                reason = reason.replace("R1 ", "R1c 深度优先：") + "；命中最近 verified 血缘"
            return SpawnExplore(idea_id=idea.id, idea_text=idea.text, reason=reason)

        # R6：续派"这次没探成"的方向（v12）——被预算掐断/基础设施故障不该等于丢一条路线
        if self.rules_v2 and capacity_ok and stability_ok:
            retry_action = self._retry_action(snapshot)
            if retry_action is not None:
                return retry_action

        # 开局：还没有任何 Idea、从未 bootstrap 过、且当前没有 Solver 在跑
        if (
            not snapshot.ideas
            and snapshot.bootstraps_done == 0
            and snapshot.running_count == 0
            and capacity_ok
            and stability_ok
        ):
            return SpawnBootstrap(reason="开局无账本：先做一次 bootstrap 侦察并产出初始 Idea")

        # R1b（v11）：所有 pending Idea 都被依赖阻塞且无人执行时，不能空等——
        # 让 reason 归纳账本、产出可解锁的新方向；控制面仍然是纯规则。
        blocked = snapshot.blocked_pending_ideas
        # 与 R2 共用图指纹去重：reason 若未改变账本，不重复唤醒，避免死结时空转烧 token。
        fingerprint = (snapshot.memories_count, snapshot.hints_count, bool(snapshot.open_ideas))
        r1b_due = (
            not self.config.dispatcher.reason_by_fingerprint
            or snapshot.reason_fingerprint != fingerprint
        )
        if (
            not ready
            and blocked
            and not snapshot.testing_ideas
            and snapshot.running_count == 0
            and snapshot.bootstraps_done > 0
            and capacity_ok
            and stability_ok
            and r1b_due
        ):
            return SpawnReason(
                reason=f"R1b 依赖阻塞（{len(blocked)} 条 pending 不可派发）：归纳账本产出可解锁方向"
            )

        # R2：图静止但已有事实且未拿到 flag → 让 reason 归纳或宣布收敛
        # M4：用图指纹去重（memories 数 / hints 数 / 是否有 open ideas 三者之一变化才 reason），
        # 替代旧的 last_task_type 启发式；开关关闭时退回旧逻辑（可秒级回滚）。
        if self.config.dispatcher.reason_by_fingerprint:
            fingerprint = (snapshot.memories_count, snapshot.hints_count, bool(snapshot.open_ideas))
            reason_due = snapshot.reason_fingerprint != fingerprint
        else:
            reason_due = snapshot.last_task_type != "reason"
        if (
            not snapshot.open_ideas
            and snapshot.running_count == 0
            and snapshot.has_verified_facts
            and not snapshot.flag_verified
            and reason_due
            and capacity_ok
            and stability_ok
        ):
            return SpawnReason(reason="图态势已变化且无运行中 Solver：归纳账本，产出新方向或宣布收敛")

        # R7 必产地板（v12）：目标未达成、无 open/running、重派预算也已用完、且**账本里连
        # 一条 fact 都没有**时，不允许静默停摆——强制一次归纳派发。
        # 边界：有 fact 的空转由 R2 负责（带图指纹去重）；若 R2 已被指纹抑制，说明上一轮
        # reason 已经"看过账本但没有新方向"，此时再强制 reason 只会烧 token 不涨认知，
        # 应当交给终止评估器判 EXHAUSTED。
        if (
            self.rules_v2
            and not snapshot.open_ideas
            and not snapshot.retryable_ideas
            and not snapshot.has_verified_facts
            and snapshot.running_count == 0
            and snapshot.bootstraps_done > 0
            and not snapshot.flag_verified
            and self._floor_due(snapshot)
            and capacity_ok
            and stability_ok
        ):
            self._floor_used[snapshot.challenge_id] = (
                self._floor_used.get(snapshot.challenge_id, 0) + 1
            )
            return SpawnReason(
                reason="R7 必产地板：图已无方向可派且重派预算用尽，强制归纳账本产出新方向"
            )

        return Wait(reason=self._wait_reason(snapshot, capacity_ok, stability_ok))

    # ------------------------------------------------------------------
    def _stability_ok(self, snapshot: ChallengeSnapshot) -> bool:
        """距上次 spawn 是否已达稳定窗（R4：稳定性优先）。"""
        since = snapshot.since_last_spawn_seconds
        return since is None or since >= self.stability_window

    # ---- R1c / R1d：选哪一条 pending ------------------------------------
    def _is_depth_preferred(self, idea: IdeaView, snapshot: ChallengeSnapshot) -> bool:
        """R1c：该方向是否直接建立在"最近验证成功"之上（把打穿变成默认）。"""
        anchor = snapshot.last_verified_id
        if not anchor:
            return False
        lineage = set(idea.parent_ids) | set(idea.depends_on)
        return any(anchor in item for item in lineage)

    def _asset_load(self, snapshot: ChallengeSnapshot) -> dict[str, int]:
        """当前各资产上的在跑方向数（用 testing 的 Idea 近似，零额外查询）。"""
        load: dict[str, int] = {}
        for idea in snapshot.testing_ideas:
            asset = (idea.asset or "").strip().lower()
            if asset:
                load[asset] = load.get(asset, 0) + 1
        return load

    def _pick_idea(self, pending: list[IdeaView], snapshot: ChallengeSnapshot | None = None) -> IdeaView:
        """选一条 pending 派发。

        - 默认 FIFO：最久未被认领的方向优先（防饿死）；
        - R1c（``rules_v2``）：血缘命中最近 verified 的方向优先（深度优先于平铺）；
        - R1d（``rules_v2``）：同资产在跑数已达上限的候选降权（避免多个 Solver 撞同一入口），
          但若全部候选都被降权，则回退到 FIFO——宁可撞资产也不要空转。
        """
        ordered = sorted(pending, key=lambda i: (i.created_at, i.id))
        if snapshot is None or not self.rules_v2:
            return ordered[0]
        preferred = [i for i in ordered if self._is_depth_preferred(i, snapshot)]
        pool = preferred or ordered
        load = self._asset_load(snapshot)
        limit = self.asset_parallel_limit
        for idea in pool:
            asset = (idea.asset or "").strip().lower()
            if not asset or load.get(asset, 0) < limit:
                return idea
        return pool[0]

    # ---- R6：续派 / 重投 -------------------------------------------------
    def _retry_action(self, snapshot: ChallengeSnapshot) -> SpawnExplore | None:
        """R6a 续派 exhausted、R6b 退避重投 blocked、stopped 需人工恢复（不自动重派）。

        退避窗用 ``age_seconds``（距上次状态变化）近似，避免"网络刚抖一下就立刻重试"。
        """
        candidates = snapshot.retryable_ideas
        if not candidates:
            return None
        backoff = self.retry_backoff
        # R6a：被预算/超时掐断的方向优先续派（有部分认知，接着上次进度最省）
        exhausted = [i for i in candidates if i.status == "exhausted"]
        if exhausted:
            idea = self._pick_idea(sorted(exhausted, key=lambda i: (-i.attempt, i.created_at)), snapshot)
            return SpawnExplore(
                idea_id=idea.id,
                idea_text=idea.text,
                retry=True,
                prior_outcome=idea.last_outcome or idea.status,
                prior_summary=idea.last_outcome_summary,
                reason=(
                    f"R6a 续派被预算掐断的方向（第 {idea.attempt} 次尝试，"
                    f"重派预算剩 {snapshot.retry_budget_left(idea) - 1} 次）"
                ),
            )
        # R6b：基础设施/模型故障 → 退避后重投（这类方向其实没被真正验证过）
        blocked = [
            i for i in candidates if i.status == "blocked" and i.age_seconds >= backoff
        ]
        if blocked:
            idea = sorted(blocked, key=lambda i: (i.attempt, i.created_at))[0]
            return SpawnExplore(
                idea_id=idea.id,
                idea_text=idea.text,
                retry=True,
                prior_outcome=idea.last_outcome or "blocked",
                prior_summary=idea.last_outcome_summary,
                reason=f"R6b 退避重投（上次为外部故障，已等待 {idea.age_seconds:.0f}s）",
            )
        return None

    def _floor_due(self, snapshot: ChallengeSnapshot) -> bool:
        """R7 是否还可以触发（按题限次，防"无限 reason 空转"）。"""
        cap = max(0, int(getattr(self.config.dispatcher, "floor_max_attempts", 2) or 0))
        return self._floor_used.get(snapshot.challenge_id, 0) < cap

    def _stale_solver(self, snapshot: ChallengeSnapshot) -> StopSolver | None:
        """R3：回收僵尸 Solver。

        M1 起**租约优先**：认领时写入 ``claim_expires_at``，Solver 看门狗每
        ``lease_renew_seconds`` 续约；过期即视为死亡（进程崩溃/挂起的可信信号）。
        无租约的旧数据退回原有 ``soft_timeout + has_progress`` 启发式，行为不变。
        """
        for solver in snapshot.solvers:
            if solver.live:
                continue  # 进程内的由 SolverRun 看门狗负责（M2）
            if solver.status not in {"running", "concluding"}:
                continue
            # ① 租约过期：最可信的死亡信号（宽限：过期但近期仍在产出则不杀）
            if solver.claim_expires_at:
                if _seconds_since(solver.claim_expires_at) <= 0:
                    continue  # 未过期
                if solver.has_progress and solver.elapsed_seconds < self.soft_timeout:
                    continue  # 仍有产出且未到软超时：给一轮宽限
                return StopSolver(
                    solver_run_id=solver.id,
                    why="R3 租约过期（心跳停止）",
                )
            # ② 无租约：旧启发式（soft_timeout + 无产出）
            if self.soft_timeout <= 0:
                continue
            if solver.elapsed_seconds < self.soft_timeout:
                continue
            if solver.has_progress:
                continue
            return StopSolver(
                solver_run_id=solver.id,
                why=f"R3 僵尸 Solver（不在进程池、超时 {solver.elapsed_seconds:.0f}s 且无产出）",
            )
        return None

    def _wait_reason(self, snapshot: ChallengeSnapshot, capacity_ok: bool, stability_ok: bool) -> str:
        if not capacity_ok:
            return f"并发已满（{snapshot.running_count}/{self.max_concurrent}），等待 Solver 收敛"
        if not stability_ok:
            return f"稳定性窗口未到（距上次派发 {snapshot.since_last_spawn_seconds or 0:.0f}s < {self.stability_window:.0f}s）"
        if snapshot.testing_ideas and not snapshot.pending_ideas:
            return "已有 Idea 正在被验证，等待其收敛"
        blocked = snapshot.blocked_pending_ideas
        if blocked:
            first = dependency_blockers(blocked[0], snapshot)
            return f"{len(blocked)} 条 Idea 等待前置依赖满足（例：{first[0] if first else '未知'}）"
        if not snapshot.ideas:
            return "等待 bootstrap 产出初始 Idea"
        return "无满足条件的动作，继续观察"
