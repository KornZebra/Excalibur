"""模型通道健康池：按窗口筛选、限流冷却、同优先级轮询、用量计量。

对标 prtseek 的多通道治理：
- **按上下文窗口筛选**：请求估算 token 超过通道 ``max_total_tokens`` 时跳过该通道，
  避免对 32k 小窗口通道盲目重试直到 context overflow（全部不足时回退最大窗口通道，
  让压缩链路接管）；
- **限流冷却（健康池）**：429/限流错误的通道进入指数冷却（30s 起步、翻倍、封顶 5 分钟），
  期间流量让给其他通道；成功调用即复位；
- **同优先级轮询（spread）**：多通道都健康时可按调用轮转起点，把限额压力摊开；
  关闭时保持「配置顺序即优先级」的原语义；
- **用量计量**：按通道累计成功/失败/限流次数与 token 用量，经
  ``GET /api/models/health`` 暴露（api_key 永不出现）。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from ..config import ChannelConfig
from .types import ChatMessage, Usage

logger = logging.getLogger(__name__)

#: 限流冷却参数：30s 起步，连续限流翻倍，封顶 5 分钟
COOLDOWN_BASE_SECONDS = 30.0
COOLDOWN_MAX_SECONDS = 300.0
#: 非限流的可重试失败（超时/5xx/网络）短暂冷却，让并发会话先走别的通道
TRANSIENT_COOLDOWN_SECONDS = 10.0
#: 窗口筛选时请求至少要给补全留的空间（低于它视为窗口不足）
MIN_COMPLETION_ROOM_TOKENS = 2048

__all__ = [
    "COOLDOWN_BASE_SECONDS",
    "COOLDOWN_MAX_SECONDS",
    "MIN_COMPLETION_ROOM_TOKENS",
    "TRANSIENT_COOLDOWN_SECONDS",
    "ChannelHealth",
    "ModelHealthPool",
    "estimate_request_tokens",
    "is_rate_limit_error",
]


def is_rate_limit_error(exc: BaseException) -> bool:
    """判断异常是否为限流（429 / rate limit / quota）。"""
    if isinstance(exc, AttributeError):
        return False
    text = f"{type(exc).__name__}: {exc}".lower()
    return "429" in text or "rate limit" in text or "quota" in text or "too many requests" in text


def estimate_request_tokens(
    messages: list[ChatMessage], tools: list[dict[str, Any]] | None = None
) -> int:
    """粗估一次请求的输入 token 数（确定性启发式，仅供通道筛选，不追求精确）。

    中文内容约 1 token/字，英文约 4 字符/token；统一按 3 字符/token 估算，
    JSON 工具 schema 结构符号多，按 6 字符/token 估算。
    """
    total_chars = 0
    for message in messages or []:
        total_chars += len(message.content or "")
        for call in getattr(message, "tool_calls", None) or []:
            total_chars += len(call.raw_arguments or "") + len(call.name or "")
    tool_chars = 0
    if tools:
        try:
            tool_chars = len(json.dumps(tools, ensure_ascii=False))
        except (TypeError, ValueError):
            tool_chars = sum(len(str(t)) for t in tools)
    return total_chars // 3 + tool_chars // 6


@dataclass
class ChannelHealth:
    """单通道健康状态与累计用量。"""

    name: str
    model: str = ""
    max_total_tokens: int = 0
    calls: int = 0
    failures: int = 0
    rate_limit_hits: int = 0
    consecutive_rate_limits: int = 0
    cooldown_until: float = 0.0
    last_error: str = ""
    last_success_ts: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    #: 最近一次跳过原因（诊断用）
    last_skip: str = ""

    def cooldown_remaining(self, *, now: float | None = None) -> float:
        now = time.monotonic() if now is None else now
        return max(0.0, self.cooldown_until - now)

    def in_cooldown(self, *, now: float | None = None) -> bool:
        return self.cooldown_remaining(now=now) > 0.0

    def note_success(self, usage: Usage | None = None) -> None:
        self.calls += 1
        self.consecutive_rate_limits = 0
        self.cooldown_until = 0.0
        self.last_success_ts = time.time()
        self.last_error = ""
        if usage is not None:
            self.prompt_tokens += usage.prompt_tokens
            self.completion_tokens += usage.completion_tokens
            self.total_tokens += usage.total_tokens or (usage.prompt_tokens + usage.completion_tokens)

    def note_rate_limit(self, error: str) -> None:
        self.failures += 1
        self.rate_limit_hits += 1
        self.consecutive_rate_limits += 1
        self.last_error = error[:200]
        delay = min(
            COOLDOWN_BASE_SECONDS * (2 ** max(0, self.consecutive_rate_limits - 1)),
            COOLDOWN_MAX_SECONDS,
        )
        self.cooldown_until = time.monotonic() + delay
        logger.warning("通道 %s 限流，冷却 %.0fs（连续第 %d 次）", self.name, delay, self.consecutive_rate_limits)

    def note_failure(self, error: str, *, transient: bool) -> None:
        self.failures += 1
        self.last_error = error[:200]
        if transient:
            self.cooldown_until = time.monotonic() + TRANSIENT_COOLDOWN_SECONDS

    def snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        remaining = self.cooldown_remaining(now=now)
        return {
            "name": self.name,
            "model": self.model,
            "maxTotalTokens": self.max_total_tokens,
            "calls": self.calls,
            "failures": self.failures,
            "rateLimitHits": self.rate_limit_hits,
            "inCooldown": remaining > 0,
            "cooldownRemainingMs": int(remaining * 1000),
            "lastError": self.last_error,
            "lastSuccessAt": self.last_success_ts,
            "promptTokens": self.prompt_tokens,
            "completionTokens": self.completion_tokens,
            "totalTokens": self.total_tokens,
            "lastSkip": self.last_skip,
        }


@dataclass
class _Candidate:
    channel: ChannelConfig
    skip_reason: str = ""


class ModelHealthPool:
    """通道健康池：持有全部通道的状态，并给出本次调用建议的候选顺序。"""

    def __init__(self, channels: list[ChannelConfig]) -> None:
        self._health: dict[str, ChannelHealth] = {}
        self.order: list[str] = []
        for channel in channels:
            name = channel.name or channel.model
            self.order.append(name)
            self._health[name] = ChannelHealth(
                name=name,
                model=channel.model,
                max_total_tokens=channel.max_total_tokens,
            )

    # ------------------------------------------------------------------
    def health_for(self, channel: ChannelConfig) -> ChannelHealth:
        name = channel.name or channel.model
        if name not in self._health:
            self._health[name] = ChannelHealth(
                name=name, model=channel.model, max_total_tokens=channel.max_total_tokens
            )
        return self._health[name]

    def plan_candidates(
        self,
        channels: list[ChannelConfig],
        *,
        estimate_tokens: int,
        spread: bool = False,
        now: float | None = None,
    ) -> tuple[list[ChannelConfig], list[str]]:
        """给出本次调用应尝试的通道顺序与跳过说明。

        返回 ``(候选通道列表, 跳过说明列表)``。规则（按顺序应用）：
        1. 冷却中的通道让位——存在非冷却通道时被跳过；全部冷却时原样尝试；
        2. 窗口不足（估算 + 最小补全空间 > max_total_tokens）的通道让位；
           全部不足时按窗口从大到小重排，交给压缩链路兜底；
        3. ``spread=True`` 且有多个候选时轮转起点，摊平限额压力。
        """
        skips: list[str] = []

        # 1) 冷却让位
        active: list[ChannelConfig] = []
        for channel in channels:
            state = self.health_for(channel)
            if state.in_cooldown(now=now):
                reason = f"限流冷却中（剩 {state.cooldown_remaining(now=now):.0f}s）"
                state.last_skip = reason
                skips.append(f"{channel.name}：{reason}")
                continue
            active.append(channel)
        if not active:
            active = list(channels)  # 全部冷却：保持原顺序硬试，宁可报错也不静默不作为

        # 2) 窗口筛选
        fitting = [
            ch
            for ch in active
            if estimate_tokens + MIN_COMPLETION_ROOM_TOKENS <= ch.max_total_tokens
        ]
        if fitting and len(fitting) < len(active):
            for ch in active:
                if ch not in fitting:
                    state = self.health_for(ch)
                    reason = (
                        f"窗口不足：估算 {estimate_tokens} + 补全 {MIN_COMPLETION_ROOM_TOKENS}"
                        f" > {ch.max_total_tokens}"
                    )
                    state.last_skip = reason
                    skips.append(f"{ch.name}：{reason}")
            active = fitting
        elif not fitting:
            # 全部不足：窗口最大的排前，触发 context overflow 后由压缩链路兜底
            active = sorted(active, key=lambda c: -c.max_total_tokens)

        # 3) 同优先级轮询
        if spread and len(active) > 1:
            self._rr = getattr(self, "_rr", 0) + 1
            start = self._rr % len(active)
            active = active[start:] + active[:start]

        return active, skips

    # ------------------------------------------------------------------
    def note_success(self, channel: ChannelConfig, usage: Usage | None) -> None:
        self.health_for(channel).note_success(usage)

    def note_failure(self, channel: ChannelConfig, exc: BaseException) -> None:
        state = self.health_for(channel)
        error = f"{type(exc).__name__}: {exc}"
        if is_rate_limit_error(exc):
            state.note_rate_limit(error)
        else:
            from .resilience import is_retryable_error

            state.note_failure(error, transient=is_retryable_error(exc))

    def snapshot(self, *, now: float | None = None) -> list[dict[str, Any]]:
        return [
            self._health[name].snapshot(now=now)
            for name in self.order
            if name in self._health
        ]
