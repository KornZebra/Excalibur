"""补全预算降级（max_tokens 超限 400 折半）测试。

部分端点对 max_tokens 超限返回 400；客户端命中后折半并记忆（通道级持久），
配合截断治理把 thinking 模型的长预算需求与端点上限对齐。
"""

from __future__ import annotations

import asyncio
from typing import Any

from ctfagent.config import ChannelConfig
from ctfagent.models.client import OpenAICompatibleClient
from ctfagent.models.types import ChatMessage, ModelResponse, Usage


def _client() -> OpenAICompatibleClient:
    channel = ChannelConfig(
        name="wb",
        provider="openai_compatible",
        base_url="http://127.0.0.1:9/v1",
        api_key="k",
        model="kimi-k3.1-pro",
        max_completion_tokens=16384,
    )
    return OpenAICompatibleClient(channel)


def test_client_halves_budget_on_max_tokens_400() -> None:
    client = _client()
    calls: list[dict[str, Any]] = []

    async def fake_stream(
        kwargs: dict[str, Any],
        messages: list[ChatMessage],
        on_delta: Any,
        on_reasoning: Any,
    ) -> ModelResponse:
        calls.append(kwargs)
        if int(kwargs["max_tokens"]) > 8192:
            raise RuntimeError("Error code: 400 - max_tokens is too large: maximum is 8192")
        return ModelResponse(content="ok", usage=Usage(model_calls=1))

    client._chat_stream = fake_stream  # type: ignore[method-assign]
    resp = asyncio.run(client.chat([ChatMessage.user("hi")]))

    assert resp.content == "ok"
    assert [int(c["max_tokens"]) for c in calls] == [16384, 8192]
    assert client._max_tokens_cap == 8192


def test_budget_cap_persists_for_subsequent_calls() -> None:
    client = _client()
    client._max_tokens_cap = 8192
    kwargs = client._build_kwargs([ChatMessage.user("hi")], None)
    assert kwargs["max_tokens"] == 8192

    # cap 不会放大显式 override，只会收窄
    kwargs2 = client._build_kwargs([ChatMessage.user("hi")], None, max_tokens_override=4096)
    assert kwargs2["max_tokens"] == 4096


def test_unrelated_400_keeps_budget() -> None:
    client = _client()

    async def fake_stream(
        kwargs: dict[str, Any],
        messages: list[ChatMessage],
        on_delta: Any,
        on_reasoning: Any,
    ) -> ModelResponse:
        raise RuntimeError("Error code: 400 - invalid model name")

    client._chat_stream = fake_stream  # type: ignore[method-assign]
    try:
        asyncio.run(client.chat([ChatMessage.user("hi")]))
    except RuntimeError as exc:
        assert "invalid model" in str(exc)
    assert client._max_tokens_cap is None
