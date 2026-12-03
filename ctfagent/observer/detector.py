"""Observer 检测器：**旁路纠偏，只提醒不决策**（升级提示词 §6.1）。

三条规则（滑动窗口，每 Solver 独立）::

    D1 同一 (tool, 归一化参数) 连续 ≥ repeat_tool_threshold 次      → 原地打转
    D2 运行 no_progress_minutes 分钟无任何 memory_write/idea_transition → 无进展漂移
    D3 与已有 failure Memory 文本相似度 ≥ failure_similarity_threshold → 重复踩坑

本模块是**纯函数 + 内存窗口**：不碰 IO、不碰时钟（``now`` 可注入）、不发事件。
触发后的动作（SSE ``efficiency_reminder`` + 注入下一轮渲染块）由
:class:`~ctfagent.orchestrator.solver_pool.SolverRun` 完成——Observer 永远不改变任务、
不停止 Solver、不写账本，只把一句话塞进「[Observer 提醒]」段。

限频：``cooldown_per_solver_minutes`` 定义冷却窗长度，``max_reminders_per_solver``
定义该窗口内最多提醒次数（默认 30 分钟内最多 2 次）；超限的 Observation 直接丢弃。
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from ..config import ObserverConfig

__all__ = [
    "D1_REPEAT_TOOL",
    "D2_NO_PROGRESS",
    "D3_REPEAT_FAILURE",
    "D5_IDEA_DISPROVED",
    "Observation",
    "ObserverDetector",
    "containment_ratio",
    "disproof_observation",
    "fingerprint",
    "normalize_arguments",
    "normalize_text",
    "semantic_overlap",
    "similarity",
]

D1_REPEAT_TOOL = "D1"
D2_NO_PROGRESS = "D2"
D3_REPEAT_FAILURE = "D3"
#: v13：账本里出现了与本 Solver 方向高度相似的排除结论（别人的 failure 否定了这条路）
D5_IDEA_DISPROVED = "D5"

#: 归一化参数时忽略的易变字段（每次都不同，不应算作"同一条命令"）
VOLATILE_KEYS = frozenset({"timestamp", "ts", "nonce", "request_id", "requestId", "call_id", "id"})

_WS = re.compile(r"\s+")
_PUNCT = re.compile(r"[^\w\u4e00-\u9fff{}:=/.\-]+")
_HEX = re.compile(r"\b[0-9a-fA-F]{16,}\b")


def normalize_text(text: str) -> str:
    """归一化文本：小写、压空白、去标点、抹掉长十六进制串。"""
    clean = _HEX.sub(" hex ", str(text or "").lower())
    clean = _WS.sub(" ", clean)
    clean = _PUNCT.sub(" ", clean)
    return clean.strip()


def normalize_arguments(arguments: dict[str, Any] | None) -> str:
    """归一化工具参数：排序键、丢弃易变字段、值截断（用于"同一条命令"判定）。"""
    if not arguments:
        return ""
    parts: list[str] = []
    for key in sorted(arguments):
        if key in VOLATILE_KEYS:
            continue
        value = arguments[key]
        if isinstance(value, (dict, list)):
            value = repr(value)
        text = _WS.sub(" ", str(value)).strip()
        if len(text) > 120:
            text = text[:120] + "…"
        parts.append(f"{key}={text}")
    return "&".join(parts)


def fingerprint(tool: str, arguments: dict[str, Any] | None) -> str:
    """``(tool, 归一化参数)`` 的短指纹。"""
    raw = f"{tool or ''}?{normalize_arguments(arguments)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]  # noqa: S324 - 非安全用途


def similarity(left: str, right: str) -> float:
    """归一化后的文本相似度（0~1，``difflib`` 实现，无第三方依赖）。"""
    a, b = normalize_text(left), normalize_text(right)
    if len(a) < 8 or len(b) < 8:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def containment_ratio(left: str, right: str, *, n: int = 2) -> float:
    """较短一方的字符 n-gram 被另一方覆盖的比例（0~1）。

    为什么需要它：SequenceMatcher 对"同一句话 + 后半段追加解释"很敏感（长的一方
    拖低分母），而"方向被完整写进了一条更长的失败结论"恰恰是 D5 要识别的情形。
    containment 以**较短方**为分母，对这种"包含关系"更稳；无关文本仍接近 0。
    """
    a, b = normalize_text(left), normalize_text(right)
    if len(a) < n or len(b) < n:
        return 0.0
    grams_a = {a[i : i + n] for i in range(len(a) - n + 1)}
    grams_b = {b[i : i + n] for i in range(len(b) - n + 1)}
    if not grams_a or not grams_b:
        return 0.0
    return len(grams_a & grams_b) / min(len(grams_a), len(grams_b))


def semantic_overlap(left: str, right: str) -> float:
    """两种判据取大：语义相近（sim）或被完整覆盖（containment）。"""
    return max(similarity(left, right), containment_ratio(left, right))


@dataclass(frozen=True)
class Observation:
    """一条检测结论（是否真的提醒由调用方 + 限频器决定）。

    ``reason`` 说明"哪里不对"，``action``（v13）说明"接下来必须怎么改"。
    只有 ``action`` 非空且开关打开时，才会升级为 **方向修正**（system 级注入）——
    单纯提醒是"可以忽略的参考信息"，方向修正是"本轮必须改变做法"，两者措辞与
    通道都不同：前者走 [Observer 提醒]，后者走 [方向修正]。
    """

    solver_run_id: str
    rule: str
    reason: str
    detail: str = ""
    #: v13：可执行的方向修正（空 = 只提醒，不改变做法）
    action: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "solverRunId": self.solver_run_id,
            "rule": self.rule,
            "reason": self.reason,
            "detail": self.detail,
            "action": self.action,
        }


def disproof_observation(
    solver_run_id: str,
    *,
    idea_text: str,
    failure_summary: str,
    score: float,
) -> Observation:
    """D5：账本新增的 failure 与本 Solver 的方向高度相似 → 该前提已被别人否定。

    与 D3 的区别：D3 是"我自己又踩了一遍同样的坑"，D5 是"别人已经把这个方向
    排除了，我还在沿着它做"——后者是 4 个 Solver 并行时最贵的浪费。
    """
    return Observation(
        solver_run_id=solver_run_id,
        rule=D5_IDEA_DISPROVED,
        reason=(
            f"账本里新增的排除结论与你的方向相似度 {score:.2f}：「{failure_summary[:80]}」，"
            f"而你正在做的是「{idea_text[:60]}」。"
        ),
        detail=f"similarity={score:.2f}",
        action=(
            "先读那条 failure 的完整内容（blackboard_query kind=failure），确认它排除的**具体条件**；"
            "若你的假设与它完全相同 → 立即 idea_transition(status=failed) 收尾，不要重跑一遍；"
            "若你的假设在某个维度上不同（不同编码/不同注入点/不同前置）→ 用一句话说明差异，"
            "只验证那个差异点，不要重复已被排除的部分。"
        ),
    )


@dataclass
class _Window:
    """单个 Solver 的滑动窗口状态。"""

    last_fingerprint: str = ""
    repeat_count: int = 0
    first_seen_at: float = 0.0
    last_progress_at: float = 0.0
    produced_count: int = 0
    prompted: set[str] = field(default_factory=set)
    reminder_times: list[float] = field(default_factory=list)


class ObserverDetector:
    """三条规则的纯逻辑实现（线程/协程内共享，非跨进程）。"""

    def __init__(self, config: ObserverConfig) -> None:
        self.config = config
        self._windows: dict[str, _Window] = {}

    # ------------------------------------------------------------------
    # 窗口管理
    # ------------------------------------------------------------------
    def _window(self, solver_run_id: str, *, now: float | None = None) -> _Window:
        stamp = time.monotonic() if now is None else now
        window = self._windows.get(solver_run_id)
        if window is None:
            window = _Window(first_seen_at=stamp, last_progress_at=stamp)
            self._windows[solver_run_id] = window
        return window

    def forget(self, solver_run_id: str) -> None:
        """Solver 结束后清理窗口（避免内存泄漏）。"""
        self._windows.pop(solver_run_id, None)

    # ------------------------------------------------------------------
    # D1：原地打转
    # ------------------------------------------------------------------
    def note_tool_call(
        self,
        solver_run_id: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        now: float | None = None,
    ) -> Observation | None:
        """记录一次工具调用；连续重复达阈值则给出 D1。"""
        window = self._window(solver_run_id, now=now)
        current = fingerprint(tool, arguments)
        if current == window.last_fingerprint:
            window.repeat_count += 1
        else:
            window.last_fingerprint = current
            window.repeat_count = 1
        threshold = max(2, int(self.config.repeat_tool_threshold))
        if window.repeat_count < threshold:
            return None
        reason = (
            f"连续 {window.repeat_count} 次执行同一条命令（{tool}），很可能在原地打转："
            "请改变参数/策略，或把这条路径写进账本（failure）后换方向。"
        )
        # 同一指纹只在达到阈值那一刻提醒一次，之后每多一次重复不再重复生成
        if current in window.prompted:
            return None
        window.prompted.add(current)
        return Observation(
            solver_run_id=solver_run_id,
            rule=D1_REPEAT_TOOL,
            reason=reason,
            detail=f"tool={tool} args={normalize_arguments(arguments)[:120]}",
            action=(
                f"同一条命令（{tool}）已连续执行 {window.repeat_count} 次且结果相同，本轮**禁止**再执行参数等价的调用。"
                "必须换一个维度推进，按顺序尝试：① 换编码/变体（大小写、URL 编码、Unicode、双重编码）；"
                "② 换注入点或参数位置（header/cookie/body/filename/排序字段）；"
                "③ 换验证方式（回显长度、时间盲注、错误页差异）；"
                "④ 若三条都不成立，立刻 idea_transition(status=failed) 写清已排除的路径并结束本任务。"
            ),
        )

    # ------------------------------------------------------------------
    # D2：无进展漂移
    # ------------------------------------------------------------------
    def note_progress(self, solver_run_id: str, *, produced_count: int = 0, now: float | None = None) -> None:
        """账本有新产出（memory_write / idea_transition）→ 刷新进度时间。"""
        stamp = time.monotonic() if now is None else now
        window = self._window(solver_run_id, now=stamp)
        window.last_progress_at = stamp
        window.produced_count = max(window.produced_count, int(produced_count))

    def check_stall(
        self, solver_run_id: str, *, produced_count: int, now: float | None = None
    ) -> Observation | None:
        """无账本产出超过 ``no_progress_minutes`` → D2。"""
        stamp = time.monotonic() if now is None else now
        window = self._window(solver_run_id, now=stamp)
        if int(produced_count) > window.produced_count:
            self.note_progress(solver_run_id, produced_count=int(produced_count), now=stamp)
            return None
        minutes = max(0, int(self.config.no_progress_minutes))
        if minutes <= 0:
            return None
        idle_seconds = stamp - window.last_progress_at
        if idle_seconds < minutes * 60:
            return None
        return Observation(
            solver_run_id=solver_run_id,
            rule=D2_NO_PROGRESS,
            reason=(
                f"已连续 {int(idle_seconds // 60)} 分钟没有任何账本产出（memory_write/idea_transition）："
                "请立即把当前确定的事实或排除的路径落账本，不要继续空转。"
            ),
            detail=f"idleSeconds={int(idle_seconds)}",
            action=(
                f"已连续 {int(idle_seconds // 60)} 分钟没有任何账本产出。先停下来写账本，再继续动作："
                "把当前**唯一确定**的结论用 memory_write 落账（看到的事实 → fact；排除的路径 → failure）；"
                "如果这一轮毫无确定结论，就说明方向本身有问题——idea_transition(status=failed) 写明原因并结束。"
            ),
        )

    # ------------------------------------------------------------------
    # D3：重复踩坑
    # ------------------------------------------------------------------
    def note_tool_result(
        self,
        solver_run_id: str,
        *,
        tool: str,
        text: str,
        failures: list[dict[str, Any]],
        now: float | None = None,
    ) -> Observation | None:
        """工具失败输出与已有 failure Memory 高度相似 → D3。"""
        self._window(solver_run_id, now=now)
        threshold = float(self.config.failure_similarity_threshold)
        probe = normalize_text(f"{tool} {text}")
        if len(probe) < 12:
            return None
        best: tuple[float, str] = (0.0, "")
        for failure in failures or []:
            summary = str(failure.get("summary") or "")
            score = similarity(probe, summary)
            if score > best[0]:
                best = (score, summary)
        if best[0] < threshold:
            return None
        return Observation(
            solver_run_id=solver_run_id,
            rule=D3_REPEAT_FAILURE,
            reason=(
                f"本次失败与账本中已排除的路径高度相似（{best[0]:.2f}）："
                f"「{best[1][:80]}」。这条坑已经踩过，请换方向或收尾。"
            ),
            detail=f"similarity={best[0]:.2f} tool={tool}",
            action=(
                f"账本里已有一条高度相似（{best[0]:.2f}）的排除结论：「{best[1][:80]}」。"
                "本轮**禁止**再用等价方法重试同一路径；要么换一个与该排除结论不冲突的新假设"
                "（用 idea_upsert 声明后再做），要么直接 idea_transition(status=failed) 收尾。"
            ),
        )

    # ------------------------------------------------------------------
    # 限频
    # ------------------------------------------------------------------
    def allow(self, solver_run_id: str, *, now: float | None = None) -> bool:
        """冷却窗内提醒次数是否未超限。"""
        stamp = time.monotonic() if now is None else now
        window = self._window(solver_run_id, now=stamp)
        cooldown = max(0.0, float(self.config.cooldown_per_solver_minutes) * 60)
        recent = [t for t in window.reminder_times if stamp - t < cooldown]
        window.reminder_times = recent
        limit = max(0, int(self.config.max_reminders_per_solver))
        return len(recent) < limit

    def mark_reminded(self, solver_run_id: str, *, now: float | None = None) -> None:
        stamp = time.monotonic() if now is None else now
        self._window(solver_run_id, now=stamp).reminder_times.append(stamp)

    def reminder_count(self, solver_run_id: str, *, now: float | None = None) -> int:
        stamp = time.monotonic() if now is None else now
        window = self._window(solver_run_id, now=stamp)
        cooldown = max(0.0, float(self.config.cooldown_per_solver_minutes) * 60)
        return len([t for t in window.reminder_times if stamp - t < cooldown])
