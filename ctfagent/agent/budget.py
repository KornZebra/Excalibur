"""预算对象：把"步数 / 墙钟 / 任务剩余"统一成一个纯函数。

背景（对标 ARTEX `agent/taskclock.go` 与 `agent/worker.go` 的 Settlement）
-----------------------------------------------------------------------
v1 的循环只有一个 ``max_iterations``，撞到上限就 ``status=max_iterations``，上层再把它
翻译成"这条方向走不通"（failed）。于是"探到一半被掐断"和"确认此路不通"被写成同一件事，
把本来还能救的路线判死。

这里把预算拆成三段，命中只**降档**不结束：

============  ==========================================  ==================================
阶段          条件                                        允许做什么
============  ==========================================  ==================================
explore       步数与墙钟都还有余量                         全部工具
settle        步数/软墙钟用尽，但硬上限还没到               账本工具 + 只读工具（写回结论）
hard_stop     硬上限到了（结算期自己也超时）                停止（结果按 exhausted 归档）
============  ==========================================  ==================================

``phase()`` 无 IO、无时钟、无随机：时间与迭代数由调用方传入，因此可以穷举单测。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

__all__ = ["AgentBudget", "BudgetPhase"]

BudgetPhase = Literal["explore", "settle", "hard_stop"]


@dataclass(frozen=True)
class AgentBudget:
    """一次 Solver 运行的预算。

    - ``explore_iterations``：主线探测允许的步数（v1 的 ``max_iterations``）；
    - ``settle_iterations``：结算阶段额外允许的步数（0 = 不启用结算，退回 v1 语义）；
    - ``explore_seconds``：软墙钟（0 = 不启用）；通常取 ``min(自身软超时, 任务剩余)``；
    - ``hard_seconds``：硬兜底（0 = 不启用）；结算期也超时后才生效；
    - ``task_remaining_seconds``：任务 deadline 剩余（None = 无任务级预算）。
    """

    explore_iterations: int
    settle_iterations: int = 0
    explore_seconds: float = 0.0
    hard_seconds: float = 0.0
    task_remaining_seconds: float | None = None

    # ------------------------------------------------------------------
    @property
    def settlement_enabled(self) -> bool:
        return self.settle_iterations > 0

    @property
    def total_iterations(self) -> int:
        return max(1, self.explore_iterations) + max(0, self.settle_iterations)

    def effective_explore_seconds(self) -> float:
        """软墙钟的有效值：``min(自身软超时, 任务剩余)``；两者都无 → 0（不启用）。

        这是 ARTEX ``taskclock`` 的夹逼语义：单次运行不能比整场任务活得更久。
        """
        candidates: list[float] = []
        if self.explore_seconds and self.explore_seconds > 0:
            candidates.append(float(self.explore_seconds))
        if self.task_remaining_seconds is not None and self.task_remaining_seconds >= 0:
            candidates.append(float(self.task_remaining_seconds))
        return min(candidates) if candidates else 0.0

    def phase(self, elapsed_seconds: float, iterations: int) -> BudgetPhase:
        """当前阶段（纯函数）。

        ``elapsed_seconds`` 为本次运行已用秒数，``iterations`` 为**已开始**的步数（1 起）。
        """
        if self.hard_seconds > 0 and elapsed_seconds >= self.hard_seconds:
            return "hard_stop"
        if not self.settlement_enabled:
            # v1 语义：没有结算阶段，撞上限就是上限
            return "explore"
        if iterations > max(1, self.explore_iterations):
            if iterations <= self.total_iterations:
                return "settle"
            return "hard_stop"
        soft = self.effective_explore_seconds()
        if soft > 0 and elapsed_seconds >= soft:
            return "settle"
        return "explore"

    def should_settle(self, elapsed_seconds: float, iterations: int) -> bool:
        return self.phase(elapsed_seconds, iterations) != "explore"
