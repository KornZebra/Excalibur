"""P1-3 模型健康池测试：窗口筛选、限流冷却、同优先级轮询、补全预算钳制、用量计量。"""

from __future__ import annotations

from typing import Any

from ctfagent.config import ChannelConfig
from ctfagent.models.health import (
    MIN_COMPLETION_ROOM_TOKENS,
    ChannelHealth,
    ModelHealthPool,
    estimate_request_tokens,
    is_rate_limit_error,
)
from ctfagent.models.resilience import ResilientModelClient, RetryPolicy
from ctfagent.models.types import ChatMessage, ModelResponse, Usage


# ---------------------------------------------------------------------------
# 基础件
# ---------------------------------------------------------------------------
class FakeChannelClient:
    """脚本化通道客户端：记录 chat kwargs，按剧本成功或抛错。"""

    def __init__(self, behaviors: list[Any]) -> None:
        self.behaviors = list(behaviors)
        self.kwargs_log: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]] | None = None,
        *,
        on_delta: Any = None,
        on_reasoning: Any = None,
        max_tokens: int | None = None,
    ) -> ModelResponse:
        self.kwargs_log.append({"max_tokens": max_tokens, "messages": messages})
        behavior = self.behaviors.pop(0) if self.behaviors else "ok"
        if isinstance(behavior, BaseException):
            raise behavior
        return ModelResponse(
            content="ok",
            finish_reason="stop",
            usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15, model_calls=1),
        )

    async def aclose(self) -> None:
        return None


def _channel(name: str, *, window: int = 120_000, max_retries: int = 1) -> ChannelConfig:
    return ChannelConfig(
        name=name,
        api_key="sk-test-key",
        model=f"model-{name}",
        max_total_tokens=window,
        max_retries=max_retries,
    )


def _messages(chars: int) -> list[ChatMessage]:
    return [ChatMessage.user("x" * chars)]


# ---------------------------------------------------------------------------
# 估算与健康状态
# ---------------------------------------------------------------------------
def test_estimate_request_tokens_scales_with_content() -> None:
    small = estimate_request_tokens(_messages(300))
    big = estimate_request_tokens(_messages(30_000))
    assert small > 0 and big > small
    # 工具 schema 计入估算
    tools = [{"type": "function", "function": {"name": "t", "description": "d" * 600}}]
    assert estimate_request_tokens(_messages(300), tools) > small


def test_is_rate_limit_error() -> None:
    assert is_rate_limit_error(RuntimeError("Error code: 429 - usage exceeds frequency limit"))
    assert is_rate_limit_error(RuntimeError("Rate limit reached"))
    assert not is_rate_limit_error(RuntimeError("connection refused"))
    assert not is_rate_limit_error(ValueError("bad request"))


def test_channel_health_cooldown_doubles_and_resets() -> None:
    state = ChannelHealth(name="a")
    state.note_rate_limit("429 too many requests")
    first = state.cooldown_remaining()
    assert first > 0
    # 连续第二次限流：冷却时间翻倍
    state.cooldown_until = 0.0
    state.note_rate_limit("429")
    assert state.cooldown_remaining() > first
    # 成功调用复位
    state.note_success(Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2, model_calls=1))
    assert not state.in_cooldown()
    assert state.calls == 1 and state.total_tokens == 2


def test_plan_candidates_skips_cooling_and_small_window() -> None:
    channels = [_channel("cooling"), _channel("tiny", window=4_000), _channel("fine")]
    pool = ModelHealthPool(channels)
    pool.health_for(channels[0]).note_rate_limit("429")
    estimate = 20_000  # tiny 窗口装不下，fine 没问题

    candidates, skips = pool.plan_candidates(channels, estimate_tokens=estimate)
    assert [c.name for c in candidates] == ["fine"]
    assert any("cooling" in s for s in skips) and any("tiny" in s for s in skips)


def test_plan_candidates_all_too_small_falls_back_largest_first() -> None:
    channels = [_channel("s", window=4_000), _channel("m", window=8_000), _channel("l", window=16_000)]
    pool = ModelHealthPool(channels)
    candidates, skips = pool.plan_candidates(channels, estimate_tokens=30_000)
    # 全部不足：按窗口从大到小重排（最大窗口通道优先触发压缩兜底），不产生跳过
    assert [c.name for c in candidates] == ["l", "m", "s"]
    assert skips == []


def test_plan_candidates_spread_rotates() -> None:
    channels = [_channel("a"), _channel("b"), _channel("c")]
    pool = ModelHealthPool(channels)
    seen: list[str] = []
    for _ in range(3):
        candidates, _ = pool.plan_candidates(channels, estimate_tokens=100, spread=True)
        seen.append(candidates[0].name)
    assert set(seen) == {"a", "b", "c"}


# ---------------------------------------------------------------------------
# ResilientModelClient 集成
# ---------------------------------------------------------------------------
def _make_client(channels, behaviors_by_channel, *, spread=False) -> tuple[ResilientModelClient, dict[str, FakeChannelClient]]:
    clients = {ch.name: FakeChannelClient(behaviors_by_channel.get(ch.name, ["ok"])) for ch in channels}
    client = ResilientModelClient(
        channels,
        policy=RetryPolicy(max_retries=1),
        client_factory=lambda ch: clients[ch.name],
        spread=spread,
    )
    return client, clients


async def test_resilient_failover_sets_cooldown_and_records_usage() -> None:
    channels = [_channel("a"), _channel("b")]
    client, clients = _make_client(
        channels,
        {"a": [RuntimeError("429 usage exceeds frequency limit")], "b": ["ok"]},
    )
    response = await client.chat(_messages(100))
    assert response.content == "ok"
    assert client.last_channel == "b"

    # a 进入限流冷却；下一次调用直接用 b，不再触碰 a
    a_state = client.health.health_for(channels[0])
    assert a_state.rate_limit_hits == 1 and a_state.in_cooldown()
    clients["b"].behaviors.clear()
    response = await client.chat(_messages(100))
    assert client.last_channel == "b"
    assert clients["b"].kwargs_log[-1]["max_tokens"] == channels[1].max_completion_tokens
    # a 只在第一次调用（抛错前记录）出现过一次，冷却后未被再次触碰
    assert len(clients["a"].kwargs_log) == 1

    snapshot = {row["name"]: row for row in client.health.snapshot()}
    assert snapshot["b"]["calls"] == 2 and snapshot["b"]["totalTokens"] == 30
    assert snapshot["a"]["rateLimitHits"] == 1


async def test_completion_budget_clamped_to_remaining_window() -> None:
    # 窗口 8000，请求估算约 30000/3 = 10000 → 剩余空间钳到最小补全空间
    channels = [_channel("a", window=8_000)]
    client, clients = _make_client(channels, {"a": ["ok"]})
    await client.chat(_messages(30_000))
    recorded = clients["a"].kwargs_log[-1]["max_tokens"]
    assert recorded == MIN_COMPLETION_ROOM_TOKENS
    # 短请求：窗口 8000 < max_completion 16384，仍按「窗口 - 估算输入」钳制
    await client.chat(_messages(100))
    short_room = channels[0].max_total_tokens - estimate_request_tokens(_messages(100))
    assert clients["a"].kwargs_log[-1]["max_tokens"] == short_room


async def test_spread_round_robin_across_healthy_channels() -> None:
    channels = [_channel("a"), _channel("b"), _channel("c")]
    client, clients = _make_client(channels, {}, spread=True)
    seen: list[str] = []
    for _ in range(3):
        await client.chat(_messages(50))
        seen.append(client.last_channel)
    assert set(seen) == {"a", "b", "c"}


# ---------------------------------------------------------------------------
# API 端点
# ---------------------------------------------------------------------------
async def test_model_health_endpoint(tmp_path) -> None:
    from .conftest import FakeModel, build_runtime

    runtime = await build_runtime(tmp_path, FakeModel())
    try:
        # 换成真实 ResilientModelClient（FakeModel 没有健康池）
        channels = [_channel("main")]
        runtime.model = ResilientModelClient(
            channels,
            policy=RetryPolicy(max_retries=1),
            client_factory=lambda ch: FakeChannelClient(["ok"]),
        )
        import httpx

        from ctfagent.app import create_app

        app = create_app(runtime.config)
        app.state.runtime = runtime
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            resp = await ac.get("/api/models/health")
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body["channels"], list) and len(body["channels"]) == 1
        row = body["channels"][0]
        assert {"name", "calls", "inCooldown", "totalTokens"} <= set(row)
        # 脱敏：api_key 不出现在任何字段
        assert "sk-test-key" not in str(body)
    finally:
        await runtime.close()
