"""Solver 生命周期包装器 + 双阶段 conclude（失败即产出）。

设计要点（对应升级提示词 §4.1）
--------------------------------
1. **双阶段**：第一阶段是正常 ReAct 执行；无论结束原因（完成 / 超时 / 取消 / 异常），
   第二阶段都会在**同一会话**追加一次收尾调用，强制模型收尾 Idea 并沉淀一条 Memory。
2. **失败即产出**：收尾若仍无产出，系统兜底自动写一条 ``failure`` Memory 并把认领的
   Idea 置为 ``failed``——"走不通"本身也是可复用产出，绝不允许任务结束时黑板为空。
3. **v1 零侵入**：只有"账本工具可用 + ``state_v2.enabled`` + ``solver.two_phase_conclude``"
   三个条件同时满足才启用包装；否则 roles 模式的 ``task`` 派发链路完全走 v1 原路径。
4. **超时判定是纯函数**：:func:`evaluate_solver_timeouts` 无 IO、无时钟，便于穷举单测。

软/硬超时
---------
- 软超时（``solver.soft_timeout_minutes``）：超过且**期间无新 Memory** → 先发一次效率提醒
  （交给 ``reminder_hook``，M4 由 Observer 转发），再宽限 ``solver.grace_minutes``；
  仍无进展才请求停止。
- 硬超时（``solver.hard_timeout_minutes``）：无条件请求停止。

"请求停止"是**协作式**的：设置 v1 循环已经在检查的 ``cancel_event``，让循环自己收尾，
因此第二阶段 conclude 仍能在同一次运行中正常执行（不依赖 asyncio 强杀）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

from ..config import AppConfig
from ..events import EventType
from ..observer.detector import (
    Observation,
    ObserverDetector,
    disproof_observation,
    semantic_overlap,
)
from ..observer.judge import ObserverJudge
from ..state.ideas import (
    ALLOWED_TRANSITIONS,
    IdeaService,
    IdeaStatus,
    coerce_status,
    status_for_outcome,
)
from ..state.memory import MemoryService
from ..state.renderer import RenderInputs, render_delta, render_worker_context

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查
    from ..agent.loop import AgentRunner, RunResult
    from ..storage.repos import Repos

logger = logging.getLogger(__name__)


def delta_due(
    steps_since: int,
    elapsed_seconds: float,
    cfg_steps: int,
    cfg_seconds: float,
) -> bool:
    """M3 双闸门：步数达标**或**时间达标即触发黑板增量刷新；cfg_steps<=0 关闭。"""
    if cfg_steps <= 0:
        return False
    return steps_since >= cfg_steps or elapsed_seconds >= cfg_seconds

#: 账本工具名（Solver 工具集包含其中任意一个才启用 conclude）
LEDGER_TOOLS: tuple[str, ...] = (
    "idea_upsert",
    "idea_transition",
    "memory_write",
    "blackboard_query",
    # v11：过程痕迹 / 持久 todo / 资产覆盖度（均为本地账本操作，无命令执行面）
    "trace_note",
    "trace_search",
    "todo_upsert",
    "todo_query",
    "coverage_query",
)

#: 收尾阶段额外允许的只读工具（让模型能在收尾前快速复核）
CONCLUDE_EXTRA_TOOLS: tuple[str, ...] = ("read_file", "grep", "bash_readonly")

CONCLUDE_INSTRUCTION = """\
【收尾阶段】本次任务即将结束（原因：{reason}）。

现在只做两件事，不要开展新方向：
1. 用 idea_transition 收尾你认领的 Idea：走通 → verified；确认此路不通 → failed 并在
   evidence_summary 里写清**已排除的路径**（这是给后续 Solver 的关键情报）；
   只是被预算/超时掐断、还有下文 → exhausted；外部故障 → blocked。
2. 用 memory_write 沉淀一条本次任务**唯一确定**的结论：成功 → fact；受阻 → failure。

如果没有确定结论，也必须写一条 failure，写明"试了什么、结果如何、为什么放弃"。
"""

#: v12：按结束原因分流的收尾词（对齐 ARTEX ``wrapup.go`` 的 ``PromptByReason``）。
#: 只写"这一次为什么结束、现在该干什么"，避免模型把"本轮到点"误读成"整题结束"。
CONCLUDE_BY_KIND: dict[str, str] = {
    # 步数/单次墙钟耗尽：这只是本轮预算，不是整题结束
    "steps": """\
【收尾阶段】本次任务预算已用尽（原因：{reason}）。

这只代表**本轮**结束，不代表整道题结束——之后会有人接着这个方向继续。
现在只做三件事，不要开展新方向、不要重跑已经跑过的命令：
1. 把已经确认但还没写回账本的结论**逐条**写回（memory_write）。
2. 用 idea_transition 收尾你认领的 Idea：
   - 已有定论且成立 → verified（写清如何验证成功）；
   - 已确认此路不通 → failed（必须写清**已排除的路径**）；
   - 只是被打断、还有下文 → exhausted（**不要写 failed**，那会把这条路线判死）。
3. 最后一段纯文本写「做到哪一步 + 下一步该做什么」，这是下一轮唯一的接力棒。
""",
    # 软超时：强调不要再花时间做重活
    "soft": """\
【收尾阶段】本次任务已运行过久且长时间没有新产出（原因：{reason}）。

不要再执行任何探测命令（重跑只会再得出同样的结论、再花一次钱）。
现在只做两件事：
1. 用 idea_transition 收尾你认领的 Idea：有定论 → verified/failed（failed 必须写清已排除的路径）；
   没探完但仍有下文 → exhausted。
2. 用 memory_write 写一条本次**唯一确定**的结论（成功 → fact；受阻 → failure）。
""",
    # 任务级到点：整场探索的结束，措辞必须与"本轮结束"区分
    "task": """\
【收尾阶段】整场挑战的时间预算已经到点（原因：{reason}）。

注意：这是**整场探索的结束**，不是本次 run 的结束——不会再有人接着这条方向跑了，
所以现在的写回就是这条路线留下的全部遗产。
现在只做两件事，不要开展新方向、不要重跑命令：
1. 用 idea_transition 收尾你认领的 Idea：有定论 → verified/failed（failed 写清已排除路径）；
   没探完 → exhausted（会被如实记录为"未完成"，而不是"已排除"）。
2. 用 memory_write 写一条最有价值的结论（已确认 → fact；走不通 → failure）。
""",
}

#: 人工停止：只写回、不探测、不复盘
CONCLUDE_STOPPED = """\
【收尾阶段】本次任务被人工停止（原因：{reason}）。

不要再执行任何命令，只做一件事：用 memory_write（必要时配合 idea_transition）把
**已经确认的结论和当前进度**写回账本，让下次接手的人不必从头再来。
写到哪算哪，不要编造没有验证过的结论。
"""


def conclude_kind(outcome: str, *, task_level: bool = False) -> str:
    """结束原因 → 收尾词种类（纯函数，便于穷举单测）。"""
    reason = (outcome or "").strip().lower()
    if reason in {"cancelled", "stopped", "human_stop", "challenge_stopped"}:
        return "stopped"
    if task_level:
        return "task"
    if reason in {"soft_timeout_no_progress"}:
        return "soft"
    return "steps"


def build_conclude_instruction(outcome: str, *, task_level: bool = False) -> str:
    """按原因挑一条收尾词（未知原因回落到通用模板）。"""
    kind = conclude_kind(outcome, task_level=task_level)
    if kind == "stopped":
        return CONCLUDE_STOPPED.format(reason=_reason_text(outcome))
    template = CONCLUDE_BY_KIND.get(kind) or CONCLUDE_INSTRUCTION
    return template.format(reason=_reason_text(outcome))

#: 结束原因 → 人类可读的收尾说明
REASON_TEXT: dict[str, str] = {
    "done": "任务正常结束",
    "hard_timeout": "已达硬超时上限",
    "soft_timeout_no_progress": "软超时且长时间无新产出",
    "cancelled": "被请求停止",
    "error": "运行期异常",
    # 来自 v1 循环的结束状态（见 AgentRunner 的 status 取值）
    "runner_error": "运行期异常",
    "runner_max_iterations": "已达迭代上限",
    # v12：两段式预算用尽（已进过结算阶段，结论已尽量写回）
    "runner_exhausted": "预算用尽（含结算阶段），本轮按可续派归档",
}

#: 兜底 Memory 的总结模板（失败即产出：绝不允许空手而归）
FALLBACK_SUMMARY: dict[str, str] = {
    "done": "任务结束但未沉淀结论：{idea}",
    "hard_timeout": "任务硬超时未产出结论：{idea}",
    "soft_timeout_no_progress": "任务超时未产出结论：{idea}",
    "cancelled": "任务被中止未产出结论：{idea}",
    "error": "任务异常结束未产出结论：{idea}",
    "runner_error": "任务异常结束未产出结论：{idea}",
    "runner_max_iterations": "任务迭代耗尽未产出结论：{idea}",
    "runner_exhausted": "任务预算用尽未产出结论：{idea}",
}

#: v1 循环状态 → Solver 状态（保持 solver_runs.status 的取值域稳定）
STATUS_MAP: dict[str, str] = {
    "completed": "done",
    "done": "done",
    "failed": "failed",
    "error": "failed",
    "cancelled": "cancelled",
    "max_iterations": "timeout",
    "timeout": "timeout",
    # v12：预算用尽（走完结算）归到 timeout 域，语义由 outcome=runner_exhausted 承载
    "exhausted": "timeout",
}


def normalize_status(status: str, outcome: str = "") -> str:
    """把循环状态/结束原因归一为 ``done|failed|cancelled|timeout``。"""
    if outcome in {"hard_timeout", "soft_timeout_no_progress"}:
        return "timeout"
    return STATUS_MAP.get(status, "done")


# ---------------------------------------------------------------------------
# 超时判定（纯函数）
# ---------------------------------------------------------------------------
def _reason_text(outcome: str) -> str:
    """结束原因 → 人类可读文本（未知原因回落到通用描述，绝不抛 KeyError）。"""
    return REASON_TEXT.get(outcome) or REASON_TEXT["done"]


@dataclass(frozen=True)
class TimeoutDecision:
    """超时判定结果：``action`` ∈ ``continue`` / ``remind`` / ``stop``。"""

    action: str
    reason: str = ""

    @property
    def should_stop(self) -> bool:
        return self.action == "stop"

    @property
    def should_remind(self) -> bool:
        return self.action == "remind"


CONTINUE = TimeoutDecision("continue")


def evaluate_solver_timeouts(
    *,
    elapsed: float,
    soft: float,
    hard: float,
    grace: float,
    has_progress: bool,
    reminder_at: float | None,
    progress_since_reminder: bool,
) -> TimeoutDecision:
    """判定一个 Solver 该继续、该提醒、还是该停止（单位：秒）。

    ``soft`` / ``hard`` / ``grace`` 为 0 表示"不启用该判定"；``reminder_at`` 为提醒时刻的
    ``elapsed`` 值（None 表示尚未提醒过）。
    """
    if hard > 0 and elapsed >= hard:
        return TimeoutDecision("stop", "hard_timeout")
    if soft <= 0:
        return CONTINUE
    if reminder_at is not None:
        if progress_since_reminder:
            return CONTINUE
        if elapsed >= reminder_at + grace:
            return TimeoutDecision("stop", "soft_timeout_no_progress")
        return CONTINUE
    if elapsed >= soft and not has_progress:
        return TimeoutDecision("remind", "soft_timeout_no_progress")
    return CONTINUE


def should_wrap(*, config: AppConfig, tool_names: list[str] | None) -> bool:
    """是否用本包装器替代裸 ``runner.run``（三个条件缺一不可）。"""
    if not (config.state_v2.enabled and config.solver.two_phase_conclude):
        return False
    if not tool_names:
        return False
    return any(name in LEDGER_TOOLS for name in tool_names)


# ---------------------------------------------------------------------------
# 结果对象
# ---------------------------------------------------------------------------
@dataclass
class ConcludeOutcome:
    """第二阶段（收尾）的结果。"""

    attempted: bool = False
    produced: bool = False
    fallback_used: bool = False
    memory_id: str | None = None
    idea_finalized: str | None = None
    skipped_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "produced": self.produced,
            "fallbackUsed": self.fallback_used,
            "memoryId": self.memory_id,
            "ideaFinalized": self.idea_finalized,
            "skippedReason": self.skipped_reason,
        }


@dataclass
class SolverSpec:
    """一次 Solver 派发的输入。"""

    challenge_id: str
    task_type: str = "explore"
    idea_id: str | None = None
    idea_text: str = ""
    handoff: str = ""
    agent_id: str = "ctf-agent"
    agent_prompt: str | None = None
    system_prompt: str | None = None
    tool_names: list[str] | None = None
    max_iterations: int | None = None
    conversation_id: str | None = None
    conversation_title: str | None = None
    parent_conversation_id: str | None = None
    #: 随会话继承的审查模式（human | audit_agent | none；None = 跟随全局 default_reviewer）
    hitl_reviewer: str | None = None
    #: 黑板（facts）共享 scope：来自 run_task 的派单指向父会话；Dispatcher 直派的为 None
    blackboard_conversation_id: str | None = None
    #: 本轮战法 ID（作战图连线来源；空 = default）
    tactic_id: str = ""
    run_id: str | None = None
    services: dict[str, Any] | None = None

    def describe(self) -> str:
        parts = [f"task_type={self.task_type}"]
        if self.idea_id:
            parts.append(f"idea={self.idea_id}")
        if self.idea_text:
            parts.append(f"idea_text={self.idea_text[:80]}")
        return " | ".join(parts)


@dataclass
class SolverResult:
    """一次 Solver 运行的最终产物。"""

    solver_run_id: str
    challenge_id: str
    task_type: str
    status: str = "done"
    outcome: str = "done"
    concluded: bool = False
    idea_id: str | None = None
    conversation_id: str | None = None
    run_id: str | None = None
    content: str = ""
    flags: list[str] = field(default_factory=list)
    iterations: int = 0
    tool_calls: int = 0
    duration_seconds: float = 0.0
    error: str | None = None
    reminders: list[str] = field(default_factory=list)
    conclude: ConcludeOutcome | None = None
    run_result: RunResult | None = None

    @property
    def solved(self) -> bool:
        return bool(self.flags)

    @property
    def succeeded(self) -> bool:
        return self.status == "done" and not self.error

    def to_dict(self) -> dict[str, Any]:
        return {
            "solverRunId": self.solver_run_id,
            "challengeId": self.challenge_id,
            "taskType": self.task_type,
            "status": self.status,
            "outcome": self.outcome,
            "concluded": self.concluded,
            "ideaId": self.idea_id,
            "conversationId": self.conversation_id,
            "runId": self.run_id,
            "iterations": self.iterations,
            "toolCalls": self.tool_calls,
            "durationSeconds": round(self.duration_seconds, 2),
            "flags": self.flags,
            "error": self.error,
            "reminders": list(self.reminders),
            "conclude": self.conclude.to_dict() if self.conclude else None,
        }


ReminderHook = Callable[[str, dict[str, Any]], Awaitable[None]]
EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]


# ---------------------------------------------------------------------------
# SolverRun
# ---------------------------------------------------------------------------
class SolverRun:
    """包装一次 Solver 执行（复用 v1 的 ReAct 循环 + 会话）。"""

    def __init__(
        self,
        *,
        spec: SolverSpec,
        config: AppConfig,
        repos: Repos,
        runner: AgentRunner,
        emit: EmitFn | None = None,
        cancel_event: asyncio.Event | None = None,
        reminder_hook: ReminderHook | None = None,
        watch_interval_seconds: float = 15.0,
        judge_model: Any = None,
    ) -> None:
        self.spec = spec
        self.config = config
        self.repos = repos
        self.runner = runner
        self.emit = emit
        self.cancel_event = cancel_event or asyncio.Event()
        self.reminder_hook = reminder_hook
        self.watch_interval = max(0.01, watch_interval_seconds)
        # v2-M4：Observer 只提醒不决策；state_v2 关闭时完全不启用（v1 行为不变）
        self.observer_enabled = bool(config.observer.enabled and config.state_v2.enabled)
        self.observer = ObserverDetector(config.observer) if self.observer_enabled else None
        # M3：运行中黑板增量刷新（0 步 = 关闭）
        self.blackboard_refresh_enabled = int(getattr(config.solver, "blackboard_refresh_steps", 0) or 0) > 0
        self._bb_steps_since = 0
        self._bb_last_at = 0.0
        from ..state.clock import now_iso as _now_iso

        self._bb_since = _now_iso()
        self.judge = ObserverJudge(config.observer.judge, model=judge_model)
        self._seen_hint_ids: set[str] = set()

        self.solver_run_id: str = spec.run_id or ""
        self.conversation_id: str | None = spec.conversation_id
        self.run_id: str | None = spec.run_id
        #: 收尾阶段的 run_id（runs.id 是主键，不能与主阶段复用；账本归因时一并统计）
        self.conclude_run_id: str = ""
        self.run_result: RunResult | None = None
        self.reminders: list[str] = []
        #: v13：方向修正队列（system 级、必须执行；与"可忽略的提醒"分开走）
        self.steers: list[str] = []
        self._steer_count = 0
        self.record: dict[str, Any] | None = None

        self._status = "done"
        self._outcome = "done"
        self._error: str | None = None
        self._stop_reason: str = ""
        self._started_monotonic = 0.0
        self._last_output = ""
        self._conclude_outcome: ConcludeOutcome | None = None

    # ------------------------------------------------------------------
    # 对外控制
    # ------------------------------------------------------------------
    def request_stop(self, reason: str = "cancelled") -> None:
        """请求停止（协作式：置位 v1 循环已在检查的 cancel_event）。"""
        self._stop_reason = self._stop_reason or reason
        self.cancel_event.set()

    @property
    def stop_requested(self) -> bool:
        return self.cancel_event.is_set()

    @property
    def elapsed_seconds(self) -> float:
        """已运行时长（秒）；未开始时为 0。"""
        if not self._started_monotonic:
            return 0.0
        return max(0.0, time.monotonic() - self._started_monotonic)

    async def add_reminder(self, text: str, *, source: str = "system") -> None:
        """记录并转发一条效率提醒（M4 由 Observer 调用）。"""
        clean = " ".join((text or "").split())
        if not clean:
            return
        self.reminders.append(clean)
        if self.reminder_hook is not None:
            try:
                await self.reminder_hook(clean, {"solverRunId": self.solver_run_id, "source": source})
            except Exception:  # noqa: BLE001 - 提醒失败不影响 Solver 执行
                logger.debug("reminder_hook 调用失败", exc_info=True)

    async def steer(self, text: str, *, source: str = "observer", rule: str = "") -> bool:
        """注入一条**可执行的方向修正**（v13，system 级、下一轮安全点生效）。

        与 :meth:`add_reminder` 的差别不只是措辞：
        - 提醒是"参考信息"，模型可以继续原计划；纠偏是"本轮必须改变做法"；
        - 纠偏有独立配额（``observer.steer_max_per_solver``），不占用提醒冷却额度；
        - 纠偏**不改 Idea 状态**——方向是否死掉由模型自己用 ``idea_transition`` 判定，
          控制面不替模型下结论。
        """
        clean = " ".join((text or "").split())
        if not clean:
            return False
        limit = max(1, int(getattr(self.config.observer, "steer_max_per_solver", 3) or 3))
        if self._steer_count >= limit:
            logger.debug("方向修正已达上限（%s 次），丢弃：rule=%s", limit, rule)
            return False
        if clean in self.steers:
            return False
        self._steer_count += 1
        self.steers.append(clean)
        await self._emit(
            EventType.EFFICIENCY_REMINDER,
            {
                "solverRunId": self.solver_run_id,
                "rule": rule or "STEER",
                "kind": "steer",
                "reason": clean,
                "action": clean,
                "source": source,
                "challengeId": self.spec.challenge_id,
            },
        )
        return True

    async def _emit(self, event_type: str, data: dict[str, Any]) -> None:
        if self.emit is None:
            return
        try:
            await self.emit(event_type, data)
        except Exception:  # noqa: BLE001 - SSE 失败不能中断解题
            logger.debug("SolverRun 事件发送失败：%s", event_type, exc_info=True)

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    async def run(self) -> SolverResult:
        self._started_monotonic = time.monotonic()
        record = await self.repos.solver_runs.create(
            challenge_id=self.spec.challenge_id,
            task_type=self.spec.task_type,
            idea_id=self.spec.idea_id,
            conversation_id=self.spec.conversation_id,
            solver_run_id=self.spec.run_id,
        )
        self.record = record
        self.solver_run_id = str(record["id"])
        # 账本写入按 solver_run_id 归因：主阶段用 solver_run_id，收尾阶段用其派生 id
        self.run_id = self.solver_run_id
        self.conclude_run_id = f"{self.solver_run_id}_conclude"
        await self._emit(
            EventType.SOLVER_SPAWNED,
            {
                "solverRunId": self.solver_run_id,
                "challengeId": self.spec.challenge_id,
                "taskType": self.spec.task_type,
                "ideaId": self.spec.idea_id,
                "ideaText": self.spec.idea_text,
                "agentId": self.spec.agent_id,
            },
        )

        # M1：先写一次心跳，避免启动窗口内无租约（TTL 内必有续约）
        await self._renew_lease()
        watchdog = asyncio.create_task(self._watchdog())
        try:
            await self._execute()
        except asyncio.CancelledError:
            self._status = "cancelled"
            self._outcome = self._stop_reason or "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001 - 任何异常都要走收尾（失败即产出）
            logger.exception("Solver %s 运行失败", self.solver_run_id)
            self._status = "failed"
            self._outcome = "error"
            self._error = f"{type(exc).__name__}: {exc}"
        finally:
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
            await self._safe_conclude()
            await self._finalize()

        return self._build_result()

    async def _execute(self) -> None:
        state_block = await self._build_state_block()
        await self._emit(
            EventType.PROGRESS,
            {
                "stage": "solver_start",
                "message": f"Solver 开始：{self.spec.describe()}",
                "solverRunId": self.solver_run_id,
            },
        )
        result = await self.runner.run(
            self.spec.handoff or f"执行任务：{self.spec.idea_text or self.spec.task_type}",
            conversation_id=self.spec.conversation_id,
            challenge_id=self.spec.challenge_id,
            agent_id=self.spec.agent_id,
            agent_prompt=self.spec.agent_prompt,
            system_prompt=self.spec.system_prompt,
            tool_names=self.spec.tool_names,
            max_iterations=self.spec.max_iterations,
            emit=self._observe_emit,
            cancel_event=self.cancel_event,
            is_sub_agent=True,
            new_conversation=self.spec.conversation_id is None,
            conversation_title=self.spec.conversation_title,
            parent_conversation_id=self.spec.parent_conversation_id,
            hitl_reviewer=self.spec.hitl_reviewer,
            blackboard_conversation_id=self.spec.blackboard_conversation_id,
            run_id=self.run_id,
            services=self.spec.services,
            state_block=state_block,
            dynamic_context=(
                self._dynamic_context
                if (self.observer_enabled or self.blackboard_refresh_enabled)
                else None
            ),
            **(await self._settlement_kwargs()),
        )
        self.run_result = result
        self.conversation_id = result.conversation_id
        self._last_output = result.content or ""
        if result.status == "cancelled":
            self._status = "cancelled"
            self._outcome = self._stop_reason or "cancelled"
        elif result.status == "completed":
            self._status = "done"
            self._outcome = "done"
        else:
            # v1 循环把模型异常/迭代耗尽收敛成 status=error|max_iterations；
            # 这里保留原始状态作为 outcome，同时把错误信息透出到 SolverResult
            self._status = result.status or "done"
            self._outcome = f"runner_{result.status}"
            self._error = result.error or self._error

    # ------------------------------------------------------------------
    # 第二阶段：收尾
    # ------------------------------------------------------------------
    async def _settlement_kwargs(self) -> dict[str, Any]:
        """v12：把预算结算参数传给循环（关闭时返回空 dict，v1 行为不变）。

        预算 = ``min(步数, 软墙钟, 任务剩余)``；命中后**不结束运行**，而是收缩工具集
        再跑 ``settlement_turns`` 步，把已有结论写回账本。
        """
        cfg = self.config
        if not (cfg.solver.settlement_v2 and cfg.state_v2.enabled):
            return {}
        turns = int(getattr(cfg.solver, "settlement_turns", 0) or 0)
        if turns <= 0:
            return {}
        soft = float(cfg.solver.soft_timeout_minutes) * 60
        hard = float(cfg.solver.hard_timeout_minutes) * 60
        return {
            "settlement_turns": turns,
            "settlement_tool_names": self._conclude_tools(),
            # 软墙钟略早于看门狗的停止阈值，保证结算期不会被超时判定打断
            "settle_after_seconds": max(0.0, soft - 60.0) if soft > 0 else 0.0,
            "hard_deadline_seconds": hard,
            "task_remaining_seconds": await self._task_remaining_seconds(),
        }

    async def _task_remaining_seconds(self) -> float | None:
        """任务 deadline 剩余秒数（无会话/无预算 → None，表示不夹逼）。"""
        try:
            session = await self.repos.challenge_sessions.get(self.spec.challenge_id)
        except Exception:  # noqa: BLE001 - 读不到预算就不夹逼
            return None
        if not session or not session.get("startedAt"):
            return None
        budget = float(session.get("timeBudgetMinutes") or 0)
        if budget <= 0:
            return None
        from ..state.clock import seconds_since

        return max(0.0, budget * 60 - seconds_since(session["startedAt"]))

    @property
    def ledger_available(self) -> bool:
        return should_wrap(config=self.config, tool_names=self.spec.tool_names)

    async def _safe_conclude(self) -> None:
        """收尾绝不允许抛异常（否则会掩盖原始结束原因）。"""
        try:
            self._conclude_outcome = await self._conclude()
        except asyncio.CancelledError:
            raise
        except BaseException:  # noqa: BLE001 - 收尾失败也必须完成状态落库
            logger.exception("Solver %s 收尾阶段失败", self.solver_run_id)
            self._conclude_outcome = ConcludeOutcome(skipped_reason="收尾阶段异常，已跳过")

    async def _conclude(self) -> ConcludeOutcome:
        cfg = self.config
        if not cfg.solver.two_phase_conclude:
            return ConcludeOutcome(skipped_reason="solver.two_phase_conclude 已关闭")
        if not cfg.state_v2.enabled:
            return ConcludeOutcome(skipped_reason="state_v2.enabled 已关闭")
        if not self.ledger_available:
            return ConcludeOutcome(
                skipped_reason="Solver 工具集不含账本工具（roles 模式默认跳过，v1 行为不变）"
            )
        if self.record is None:
            return ConcludeOutcome(skipped_reason="solver_run 尚未落库")

        reason = self._outcome
        await self.repos.solver_runs.mark_concluding(self.solver_run_id)
        await self._emit(
            EventType.PROGRESS,
            {
                "stage": "solver_conclude",
                "message": f"进入收尾阶段（{REASON_TEXT.get(reason, reason)}）",
                "solverRunId": self.solver_run_id,
            },
        )

        before = await self._ledger_memory_count()
        remaining = await self._task_remaining_seconds()
        instruction = build_conclude_instruction(
            reason, task_level=(remaining is not None and remaining <= 0)
        )
        if self.reminders:
            instruction += "\n【本轮收到的效率提醒】\n" + "\n".join(f"- {r}" for r in self.reminders)

        try:
            conclude_run = await self.runner.run(
                instruction,
                conversation_id=self.conversation_id,
                challenge_id=self.spec.challenge_id,
                agent_id=self.spec.agent_id,
                agent_prompt=self.spec.agent_prompt,
                system_prompt=self.spec.system_prompt,
                tool_names=self._conclude_tools(),
                max_iterations=max(1, cfg.solver.max_conclude_iterations),
                emit=self._observe_emit,
                cancel_event=asyncio.Event(),  # 收尾阶段不受停止信号影响
                is_sub_agent=True,
                new_conversation=self.conversation_id is None,
                conversation_title=self.spec.conversation_title or "收尾阶段",
                parent_conversation_id=self.spec.parent_conversation_id,
                hitl_reviewer=self.spec.hitl_reviewer,
                blackboard_conversation_id=self.spec.blackboard_conversation_id,
                run_id=self.conclude_run_id,
                services=self.spec.services,
                state_block=await self._build_state_block(),
            )
            self.conversation_id = conclude_run.conversation_id
            if conclude_run.content:
                self._last_output = conclude_run.content
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 收尾调用失败 → 直接走系统兜底
            logger.warning("Solver %s 收尾调用失败：%s", self.solver_run_id, exc)
            return await self._fallback_conclude(reason, note=f"收尾调用失败：{exc}")

        after = await self._ledger_memory_count()
        if after > before:
            # 有写回 → 不覆盖 Solver 的结论；但如果它忘了置状态，这里补一个可重派终态
            finalized = await self._finalize_idea(reason, produced=True)
            return ConcludeOutcome(attempted=True, produced=True, idea_finalized=finalized)
        return await self._fallback_conclude(reason, note="")

    async def _ledger_memory_count(self) -> int:
        """主阶段 + 收尾阶段累计沉淀的 Memory 条数。"""
        main = await self.repos.memories.count_for_solver(self.solver_run_id)
        conclude = await self.repos.memories.count_for_solver(self.conclude_run_id)
        return main + conclude

    def _conclude_tools(self) -> list[str]:
        """收尾工具集：账本工具 + 少量只读工具（受限子集，避免收尾阶段跑偏）。"""
        names = set(self.spec.tool_names or [])
        extra = [t for t in CONCLUDE_EXTRA_TOOLS if t in names or t in {"read_file", "grep"}]
        ordered = [t for t in LEDGER_TOOLS if t in names]
        for tool in extra:
            if tool not in ordered:
                ordered.append(tool)
        # 注册表里必须有该工具，否则会被工具装配层忽略；这里只做保守过滤
        return ordered or list(LEDGER_TOOLS)

    async def _fallback_conclude(self, reason: str, *, note: str) -> ConcludeOutcome:
        """系统兜底：写入 failure Memory，并把认领的 Idea 置为 failed。"""
        outcome = ConcludeOutcome(attempted=True, produced=False, fallback_used=True)
        idea_label = self.spec.idea_text[:80] or self.spec.idea_id or "(未声明方向)"
        summary = FALLBACK_SUMMARY.get(reason, FALLBACK_SUMMARY["done"]).format(idea=idea_label)
        body = "\n".join(
            [
                f"task_type={self.spec.task_type}",
                f"status={self._status}",
                f"outcome={reason}",
                f"agent={self.spec.agent_id}",
                f"工具调用数={self.run_result.tool_calls if self.run_result else 0}",
                f"迭代数={self.run_result.iterations if self.run_result else 0}",
                f"备注={note or '(无)'}",
                "最后输出（截断）：",
                (self._last_output or "(无输出)")[:800],
            ]
        )
        try:
            memory = await MemoryService(self.repos).write(
                self.spec.challenge_id,
                "failure",
                summary,
                body=body,
                source="agent",
                solver_run_id=self.solver_run_id,
                actor="system",
            )
            outcome.memory_id = memory["id"]
        except Exception:  # noqa: BLE001 - 兜底写入失败也不能抛
            logger.exception("Solver %s 兜底 Memory 写入失败", self.solver_run_id)

        outcome.idea_finalized = await self._force_fail_idea(reason)
        await self._emit(
            EventType.SOLVER_CONCLUDED,
            {
                "solverRunId": self.solver_run_id,
                "challengeId": self.spec.challenge_id,
                "outcome": reason,
                "concluded": True,
                "fallbackUsed": True,
                "memoryId": outcome.memory_id,
                "ideaId": self.spec.idea_id,
            },
        )
        return outcome

    async def _force_fail_idea(self, reason: str) -> str | None:
        """兼容入口（v11 语义）：兜底把未收敛的 Idea 收尾。

        v12 起按结束原因分流（:func:`status_for_outcome`）：预算掐断 → ``exhausted``（可重派），
        外部故障 → ``blocked``（可重投），人工停止 → ``stopped``——**不再一律判 failed**。
        """
        return await self._finalize_idea(reason, produced=False)

    async def _finalize_idea(self, reason: str, *, produced: bool) -> str | None:
        """把本 Solver 认领且仍停在 ``testing`` 的 Idea 收尾成确定性终态。

        两个作用：

        1. **失败即产出**：零写回时也要留下结论，不能让 Idea 悬空；
        2. **防悬空**：模型收尾时忘了 ``idea_transition`` 的话，Idea 会永远停在 ``testing``，
           而终止门要求 ``open_ideas`` 为空——那会一直等到时间预算耗尽才结束。

        按原因分流：预算/超时 → ``exhausted``，故障 → ``blocked``，人工停止 → ``stopped``，
        这三者都能被 Policy 重派（受 ``attempt/max_attempts`` 约束），所以"掐断"不再等于"丢路线"。
        """
        if not self.spec.idea_id:
            return None
        idea = await self.repos.ideas.get(self.spec.idea_id)
        if idea is None:
            return None
        current = coerce_status(idea["status"])
        if current is not IdeaStatus.TESTING:
            # 模型已自行收尾（verified/failed/exhausted/...）：尊重它的判断
            return None
        target = status_for_outcome(reason)
        if target not in ALLOWED_TRANSITIONS[current]:
            target = IdeaStatus.EXHAUSTED
        summary = (
            f"系统兜底收尾（{_reason_text(reason)}）："
            + ("本次有写回但未置状态，判为可续派" if produced else "Solver 未产出可复用的结论")
        )
        try:
            result = await IdeaService(self.repos).transition(
                self.spec.challenge_id,
                self.spec.idea_id,
                target,
                evidence_summary=summary,
                actor="system",
                solver_run_id=self.solver_run_id,
            )
            return result.to_status.value
        except Exception:  # noqa: BLE001
            logger.debug("兜底收尾失败（Idea %s）", self.spec.idea_id, exc_info=True)
            return None

    # ------------------------------------------------------------------
    async def _finalize(self) -> None:
        status = normalize_status(self._status, self._outcome)
        self._status = status  # 让 SolverResult 与落库状态一致
        concluded = bool(
            self._conclude_outcome
            and (self._conclude_outcome.produced or self._conclude_outcome.fallback_used)
        )
        if self.observer is not None:
            self.observer.forget(self.solver_run_id)
        try:
            await self.repos.solver_runs.finish(
                self.solver_run_id,
                status=status,
                outcome=self._outcome,
                concluded=concluded,
                error=self._error,
                conversation_id=self.conversation_id,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Solver %s 状态落库失败", self.solver_run_id)
        await self._emit(
            EventType.SOLVER_CONCLUDED,
            {
                "solverRunId": self.solver_run_id,
                "challengeId": self.spec.challenge_id,
                "status": status,
                "outcome": self._outcome,
                "concluded": concluded,
                "ideaId": self.spec.idea_id,
                "durationSeconds": round(time.monotonic() - self._started_monotonic, 2),
                "flags": list(self.run_result.flags) if self.run_result else [],
            },
        )

    def _build_result(self) -> SolverResult:
        result = SolverResult(
            solver_run_id=self.solver_run_id,
            challenge_id=self.spec.challenge_id,
            task_type=self.spec.task_type,
            status=self._status,
            outcome=self._outcome,
            concluded=bool(
                self._conclude_outcome
                and (self._conclude_outcome.produced or self._conclude_outcome.fallback_used)
            ),
            idea_id=self.spec.idea_id,
            conversation_id=self.conversation_id,
            run_id=self.run_id,
            content=self._last_output,
            flags=list(self.run_result.flags) if self.run_result else [],
            iterations=self.run_result.iterations if self.run_result else 0,
            tool_calls=self.run_result.tool_calls if self.run_result else 0,
            duration_seconds=time.monotonic() - self._started_monotonic,
            error=self._error,
            reminders=list(self.reminders),
            conclude=self._conclude_outcome,
            run_result=self.run_result,
        )
        return result

    # ------------------------------------------------------------------
    # 看门狗（软/硬超时）
    # ------------------------------------------------------------------
    async def _renew_lease(self) -> None:
        """M1：续约（solver_runs.heartbeat_at + ideas.claim_expires_at）。

        失败只记 debug，不中断解题——宁可让 policy 用宽限判定，也不要因续约异常杀任务。
        """
        cfg = self.config.solver
        ttl = int(getattr(cfg, "lease_ttl_seconds", 0) or 0)
        if ttl <= 0:
            return
        try:
            await self.repos.solver_runs.renew_lease(self.solver_run_id, ttl_seconds=ttl)
            if self.spec.idea_id:
                from ..state.clock import iso_after

                # 只刷新租约，不改状态（改状态会绕过状态机并跳掉 attempt 计数）
                await self.repos.ideas.touch_claim(
                    self.spec.idea_id,
                    claimed_by=self.solver_run_id,
                    claim_expires_at=iso_after(ttl / 60.0),
                )
        except Exception:  # noqa: BLE001
            logger.debug("Solver %s 租约续约失败", self.solver_run_id, exc_info=True)

    async def _watchdog(self) -> None:
        soft = self.config.solver.soft_timeout_minutes * 60
        hard = self.config.solver.hard_timeout_minutes * 60
        grace = self.config.solver.grace_minutes * 60
        reminder_at: float | None = None
        reminder_count = 0
        while True:
            await asyncio.sleep(self.watch_interval)
            # M1：每轮续约（watch_interval 默认 15s，TTL 180s → 12 次机会）
            await self._renew_lease()
            elapsed = time.monotonic() - self._started_monotonic
            try:
                count = await self.repos.memories.count_for_solver(self.solver_run_id)
            except Exception:  # noqa: BLE001 - 查询失败按"有进展"处理（宁可漏杀不可误杀）
                logger.debug("Solver 进度查询失败", exc_info=True)
                count = max(reminder_count, 1)
            has_progress = count > 0
            progress_since_reminder = count > reminder_count
            # M4-Observer D2：账本长时间无产出 → 旁路提醒（与超时看门狗互不替代）
            if self.observer is not None:
                try:
                    stall = self.observer.check_stall(self.solver_run_id, produced_count=count)
                    if stall is not None:
                        await self._observer_remind(stall)
                except Exception:  # noqa: BLE001
                    logger.debug("Observer D2 检测失败", exc_info=True)
            decision = evaluate_solver_timeouts(
                elapsed=elapsed,
                soft=soft,
                hard=hard,
                grace=grace,
                has_progress=has_progress,
                reminder_at=reminder_at,
                progress_since_reminder=progress_since_reminder,
            )
            if decision.should_remind:
                reminder_at = elapsed
                reminder_count = count
                await self.add_reminder(
                    f"已运行 {int(elapsed // 60)} 分钟仍无新产出：请立刻收窄方向，"
                    "或把已排除的路径写进黑板后结束本轮。",
                    source="watchdog",
                )
                continue
            if decision.should_stop:
                logger.info("Solver %s 触发超时停止：%s", self.solver_run_id, decision.reason)
                self.request_stop(decision.reason)
                return

    # ------------------------------------------------------------------
    # Observer（旁路纠偏：只提醒，不改变任务）
    # ------------------------------------------------------------------
    async def _observe_emit(self, event_type: str, data: dict[str, Any] | None = None) -> None:
        """包装 emit：在不改变 v1 事件流的前提下旁听工具调用/失败。"""
        payload = data or {}
        if self.observer is not None:
            try:
                observation = self._inspect_event(event_type, payload)
                if observation is None and event_type == EventType.TOOL_RESULT and payload.get("isError"):
                    observation = await self._check_repeat_failure(
                        str(payload.get("name") or ""), str(payload.get("result") or "")
                    )
                if observation is not None:
                    await self._observer_remind(observation)
            except Exception:  # noqa: BLE001 - 观察者异常绝不能影响解题
                logger.debug("Observer 检测失败", exc_info=True)
        await self._emit(event_type, payload)

    def _inspect_event(self, event_type: str, payload: dict[str, Any]) -> Observation | None:
        """把事件喂给检测器（D1 看 tool_call，D3 看失败的 tool_result）。"""
        assert self.observer is not None
        if event_type == EventType.TOOL_CALL:
            return self.observer.note_tool_call(
                self.solver_run_id,
                str(payload.get("name") or ""),
                payload.get("arguments") or {},
            )
        if event_type == EventType.TOOL_RESULT and payload.get("isError"):
            return None  # D3 需要账本里的 failure 文本，异步取（见 _check_repeat_failure）
        return None

    async def _check_repeat_failure(self, tool: str, text: str) -> Observation | None:
        """D3：失败输出与账本里已排除的路径比对。"""
        if self.observer is None:
            return None
        failures = await MemoryService(self.repos).failures(self.spec.challenge_id, limit=20)
        return self.observer.note_tool_result(self.solver_run_id, tool=tool, text=text, failures=failures)

    async def _observer_remind(self, observation: Observation) -> None:
        """限频 → （可选判官）→ 注入提醒 + 发 efficiency_reminder 事件。"""
        if self.observer is None:
            return
        if not self.observer.allow(self.solver_run_id):
            logger.debug("Observer 提醒被限频丢弃：%s", observation.rule)
            return
        if self.judge.enabled:
            confirmed = await self.judge.confirm(observation, task=self.spec.idea_text or self.spec.task_type)
            if not confirmed:
                return
        self.observer.mark_reminded(self.solver_run_id)
        # v13：能给出"必须怎么做"时升级为方向修正（system 级），否则退回纯提醒
        action = (observation.action or "").strip()
        if action and bool(getattr(self.config.observer, "steer_actions", True)):
            steered = await self.steer(
                f"[{observation.rule}] {observation.reason}\n→ 必须执行：{action}",
                source="observer",
                rule=observation.rule,
            )
            if steered:
                return
        await self.add_reminder(f"[Observer/{observation.rule}] {observation.reason}", source="observer")
        await self._emit(
            EventType.EFFICIENCY_REMINDER,
            {
                **(observation.to_dict()),
                "challengeId": self.spec.challenge_id,
                "reason": observation.reason,
            },
        )

    async def _blackboard_delta(self) -> str:
        """M3：按步数/时间双闸门，返回"他人新增事实"的增量摘要。

        只报**别人**的产出；措辞允许忽略，避免打断当前思路。
        """
        cfg = self.config.solver
        steps = int(getattr(cfg, "blackboard_refresh_steps", 0) or 0)
        if steps <= 0:
            return ""
        interval = float(getattr(cfg, "blackboard_refresh_seconds", 90) or 0)
        self._bb_steps_since += 1
        now = time.monotonic()
        if not delta_due(self._bb_steps_since, now - self._bb_last_at, steps, interval):
            return ""
        self._bb_steps_since = 0
        self._bb_last_at = now
        try:
            fresh = await self.repos.memories.list_since(
                self.spec.challenge_id,
                since_iso=self._bb_since,
                exclude_solver_run_id=self.solver_run_id,
                limit=3,
            )
        except Exception:  # noqa: BLE001 - 增量查询失败不中断解题
            logger.debug("黑板增量查询失败", exc_info=True)
            return ""
        if not fresh:
            return ""
        newest = str(fresh[0].get("createdAt") or "")
        if newest:
            self._bb_since = newest
        # v13 D5：别人的 failure 可能已经否定了我这条路——必须在烧下一轮之前告诉模型
        await self._check_disproof(fresh)
        return (
            "【黑板更新（其他 Solver 的新事实，可参考也可忽略）】\n"
            + render_delta(fresh, limit=3)
        )

    async def _check_disproof(self, fresh: list[dict[str, Any]]) -> None:
        """D5：账本新增的 failure 与本 Solver 的方向高度相似 → 前提已被推翻。"""
        if self.observer is None:
            return
        idea_text = (self.spec.idea_text or "").strip()
        if len(idea_text) < 8:
            return
        threshold = float(getattr(self.config.observer, "disproof_similarity_threshold", 0.7) or 0)
        if threshold <= 0:
            return
        for memory in fresh or []:
            if str(memory.get("kind") or "") != "failure":
                continue
            summary = str(memory.get("summary") or "")
            score = semantic_overlap(idea_text, summary)
            if score < threshold:
                continue
            await self._observer_remind(
                disproof_observation(
                    self.solver_run_id,
                    idea_text=idea_text,
                    failure_summary=summary,
                    score=score,
                )
            )
            return

    async def _dynamic_context(self) -> str:
        """逐轮动态上下文：方向修正（必须执行）+ 提醒/hint（可参考）+ 黑板增量。"""
        blocks: list[str] = []
        # v13：方向修正优先级最高，且措辞与"提醒"明确区分——模型对"可忽略"的信息会无视
        if self.steers:
            pending = list(dict.fromkeys(self.steers))
            self.steers.clear()
            blocks.append(
                "【方向修正（系统规则触发，本轮必须执行）】\n"
                + "\n".join(f"- {text}" for text in pending)
                + "\n（这不是建议：如果确实做不到，就在账本里写明为什么做不到并收尾，"
                "不要重复被禁止的做法。）"
            )
        lines: list[str] = []
        if self.reminders:
            lines.extend(f"- {text}" for text in dict.fromkeys(self.reminders))
            self.reminders.clear()
        if self.config.state_v2.enabled:
            try:
                hints = await MemoryService(self.repos).recent(
                    self.spec.challenge_id, limit=10, kinds=["hint"]
                )
            except Exception:  # noqa: BLE001 - 账本查询失败不中断解题
                logger.debug("hint 查询失败", exc_info=True)
                hints = []
            for hint in hints:
                memory_id = str(hint.get("id") or "")
                if not memory_id or memory_id in self._seen_hint_ids:
                    continue
                self._seen_hint_ids.add(memory_id)
                lines.append(f"- [人类提示] {hint.get('summary') or ''}")
        if lines:
            blocks.append("【Observer / 人类提醒（只提醒，不改变你被派发的任务）】\n" + "\n".join(lines))
        # M3：黑板增量（其他 Solver 的新事实）
        delta = await self._blackboard_delta()
        if delta:
            blocks.append(delta)
        return "\n\n".join(blocks)

    # ------------------------------------------------------------------
    # 渲染式上下文
    # ------------------------------------------------------------------
    async def _build_state_block(self) -> str:
        renderer_cfg = self.config.state_v2.renderer
        if not (self.config.state_v2.enabled and renderer_cfg.enabled):
            return ""
        challenge = await self.repos.challenges.get(self.spec.challenge_id)
        open_ideas = await self.repos.ideas.list(
            self.spec.challenge_id, statuses=["testing", "pending"], limit=renderer_cfg.idea_top
        )
        closed = await self.repos.ideas.list(
            self.spec.challenge_id,
            statuses=[
                "verified",
                "failed",
                "skipped",
                # v12：可重派终态也要让模型看到，否则它会重新声明同一方向
                "exhausted",
                "blocked",
                "stopped",
            ],
            limit=renderer_cfg.idea_top,
        )
        ideas = (open_ideas + closed)[: renderer_cfg.idea_top]
        memories = await MemoryService(self.repos).recent(
            self.spec.challenge_id,
            limit=renderer_cfg.memory_top,
            diversify=bool(getattr(renderer_cfg, "diversify_memories", True)),
        )
        # v11：持久 todo 链与资产覆盖度（旧库未迁移时静默跳过，不影响 Worker 上下文）
        try:
            todos = await self.repos.challenge_todos.list(self.spec.challenge_id, limit=5)
        except Exception:  # noqa: BLE001
            logger.debug("持久 todo 读取失败", exc_info=True)
            todos = []
        try:
            coverage = await self.repos.asset_index.coverage(self.spec.challenge_id, limit=5)
        except Exception:  # noqa: BLE001
            logger.debug("资产覆盖度读取失败", exc_info=True)
            coverage = []
        session = await self.repos.challenge_sessions.get(self.spec.challenge_id)
        elapsed_minutes: float | None = None
        remaining: float | None = None
        if session and session.get("startedAt"):
            from ..state.clock import seconds_since

            elapsed_minutes = seconds_since(session["startedAt"]) / 60
            budget = float(session.get("timeBudgetMinutes") or 0)
            if budget > 0:
                remaining = max(0.0, budget - elapsed_minutes)
        return render_worker_context(
            challenge,
            {
                "id": self.solver_run_id,
                "taskType": self.spec.task_type,
                "ideaId": self.spec.idea_id,
                "ideaText": self.spec.idea_text,
                "handoff": self.spec.handoff,
            },
            budget_tokens=renderer_cfg.budget_tokens,
            idea_top=renderer_cfg.idea_top,
            memory_top=renderer_cfg.memory_top,
            handoff_max_chars=renderer_cfg.handoff_max_chars,
            inputs=RenderInputs(
                ideas=ideas,
                memories=memories,
                idea_sources=await self.repos.ideas.sources_of(
                    self.spec.challenge_id, [str(i.get("id") or "") for i in ideas]
                ),
                own_idea_id=self.spec.idea_id,
                own_solver_run_id=self.solver_run_id,
                observer_reminders=list(self.reminders),
                todos=todos,
                asset_coverage=coverage,
                elapsed_minutes=elapsed_minutes,
                time_remaining_minutes=remaining,
            ),
        )


# ---------------------------------------------------------------------------
# SolverPool
# ---------------------------------------------------------------------------
class PoolFullError(RuntimeError):
    """并发已达上限（由 Dispatcher 负责在派发前检查）。"""


class SolverPool:
    """Solver 并发池：负责并发上限、后台任务登记与统一收尾。

    并发上限由本池**强制**（与模型行为无关），Dispatcher 只做"要不要派发"的决策。
    """

    def __init__(
        self,
        *,
        config: AppConfig,
        repos: Repos,
        runner_factory: Callable[[], AgentRunner],
        emit: EmitFn | None = None,
        reminder_hook: ReminderHook | None = None,
        max_concurrent: int | None = None,
        watch_interval_seconds: float = 15.0,
        judge_model: Any = None,
    ) -> None:
        self.config = config
        self.repos = repos
        self.runner_factory = runner_factory
        self.emit = emit
        self.reminder_hook = reminder_hook
        #: M4：Observer 判官用的小模型通道（None ⇒ 判官关闭，提醒直接放行）
        self.judge_model = judge_model
        self.max_concurrent = max(1, max_concurrent or config.dispatcher.max_concurrent_solvers)
        self.watch_interval = watch_interval_seconds
        self._runs: dict[str, SolverRun] = {}
        self._tasks: dict[str, asyncio.Task[SolverResult]] = {}
        self._results: dict[str, SolverResult] = {}
        self._seq = 0
        #: v13：控制回路的唤醒事件（None ⇒ 纯轮询）。Solver 一结束就 set，
        #: 让 Dispatcher 不必等满一个 interval 才发起下一轮决策。
        self.wake_event: asyncio.Event | None = None

    # ------------------------------------------------------------------
    def attach_wake(self, event: asyncio.Event | None) -> None:
        """绑定控制回路的唤醒事件（由 Dispatcher 在构造时调用；None 即解绑）。"""
        self.wake_event = event

    def _wake_dispatcher(self) -> None:
        """唤醒控制回路（尽力而为，绝不抛异常：end-of-task 回调里抛会污染事件循环）。"""
        event = self.wake_event
        if event is None:
            return
        try:
            event.set()
        except Exception:  # noqa: BLE001
            logger.debug("唤醒 Dispatcher 失败", exc_info=True)

    # ------------------------------------------------------------------
    def has_capacity(self) -> bool:
        return len(self._tasks) < self.max_concurrent

    @property
    def capacity(self) -> int:
        return max(0, self.max_concurrent - len(self._tasks))

    def active(self) -> list[SolverRun]:
        return list(self._runs.values())

    def stats(self) -> dict[str, int]:
        return {
            "active": len(self._tasks),
            "capacity": self.capacity,
            "maxConcurrent": self.max_concurrent,
            "finished": len(self._results),
        }

    def results(self) -> list[SolverResult]:
        return list(self._results.values())

    # ------------------------------------------------------------------
    def _launch(
        self,
        spec: SolverSpec,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> tuple[SolverRun, asyncio.Task[SolverResult]]:
        if not self.has_capacity():
            raise PoolFullError(
                f"并发已达上限 {self.max_concurrent}（active={len(self._tasks)}）；先等待 Solver 收敛。"
            )
        run = SolverRun(
            spec=spec,
            config=self.config,
            repos=self.repos,
            runner=self.runner_factory(),
            emit=self.emit,
            cancel_event=cancel_event,
            reminder_hook=self.reminder_hook,
            watch_interval_seconds=self.watch_interval,
            judge_model=self.judge_model,
        )
        self._seq += 1
        key = f"slot{self._seq}"
        task: asyncio.Task[SolverResult] = asyncio.create_task(
            run.run(), name=f"solver:{spec.task_type}:{spec.idea_id or '-'}"
        )
        self._runs[key] = run
        self._tasks[key] = task
        task.add_done_callback(partial(self._collect, key, run))
        return run, task

    def _collect(self, key: str, run: SolverRun, task: asyncio.Task[SolverResult]) -> None:
        """任务结束回调：登记结果并释放并发额度（绝不抛异常）。"""
        self._tasks.pop(key, None)
        self._runs.pop(key, None)
        # v13：无论正常结束/取消/异常，都唤醒控制回路——那一刻"槽位 + 账本"都已变化，
        # 继续等满 interval 只会平白空转一个轮询周期。
        self._wake_dispatcher()
        try:
            result = task.result()
        except asyncio.CancelledError:
            logger.info("Solver 任务被取消：%s", run.solver_run_id)
            return
        except Exception:  # noqa: BLE001
            logger.exception("Solver 任务异常：%s", run.solver_run_id)
            return
        if result.solver_run_id:
            self._results[result.solver_run_id] = result

    def start(
        self,
        spec: SolverSpec,
        *,
        cancel_event: asyncio.Event | None = None,
    ) -> SolverRun:
        """创建并**后台**启动一个 Solver（达到上限时抛 :class:`PoolFullError`）。"""
        run, _ = self._launch(spec, cancel_event=cancel_event)
        return run

    async def run_solver(self, spec: SolverSpec) -> SolverResult:
        """前台运行一个 Solver（等待其完成，含收尾阶段）。"""
        _, task = self._launch(spec)
        return await asyncio.shield(task)

    async def wait_all(self) -> list[SolverResult]:
        """等待全部在跑的 Solver 结束（返回本轮收集到的结果）。"""
        while self._tasks:
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)
        return self.results()

    async def cancel_all(
        self,
        reason: str = "challenge_stopped",
        *,
        grace_seconds: float = 5.0,
        force: bool = True,
    ) -> None:
        """停止全部 Solver。

        先请求协作式停止，``force=True`` 时再取消其 asyncio 任务：协作式停止只能等
        当前模型调用/工具执行自然返回（最长可达数百秒），人工停止必须尽快生效。
        取消后给 ``grace_seconds`` 宽限让 finally 里的状态落库与 SOLVER_CONCLUDED
        事件完成，仍未结束则二次取消并等待归档。
        """
        for run in self.active():
            run.request_stop(reason)
        if force:
            for task in list(self._tasks.values()):
                if not task.done():
                    task.cancel()
        deadline = time.monotonic() + max(0.0, grace_seconds)
        while self._tasks and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if self._tasks:
            # 二次取消：打断收尾中仍阻塞的 await，随后等待归档完成
            for task in list(self._tasks.values()):
                if not task.done():
                    task.cancel()
            await asyncio.gather(*list(self._tasks.values()), return_exceptions=True)


__all__ = [
    "CONCLUDE_BY_KIND",
    "CONCLUDE_EXTRA_TOOLS",
    "CONCLUDE_INSTRUCTION",
    "CONCLUDE_STOPPED",
    "LEDGER_TOOLS",
    "ConcludeOutcome",
    "PoolFullError",
    "SolverPool",
    "SolverResult",
    "SolverRun",
    "SolverSpec",
    "TimeoutDecision",
    "build_conclude_instruction",
    "conclude_kind",
    "evaluate_solver_timeouts",
    "should_wrap",
]
