"""thinking 模式 reasoning_content 回传适配测试。

GLM/SiliconFlow 等 thinking 端点要求多轮对话时 assistant 历史携带
``reasoning_content`` 字段，否则 400（"must be passed back to the API"）；
DeepSeek 官方端点则相反、拒绝该字段。适配策略：
- 序列化层 ``ChatMessage.to_openai(echo_reasoning=True)`` 携带该字段；
- 通道配置 ``echo_reasoning: None(自动探测)/True(强制)/False(禁止)``；
- 客户端首次命中该 400 时自动翻转并重试（进程内记忆）。
"""

from __future__ import annotations

import asyncio
from typing import Any

from ctfagent.config import ChannelConfig
from ctfagent.models.client import OpenAICompatibleClient
from ctfagent.models.types import ChatMessage, ModelResponse, ToolCall, Usage


def _channel(**overrides: Any) -> ChannelConfig:
    base: dict[str, Any] = {
        "name": "glm-think",
        "provider": "openai_compatible",
        "base_url": "http://127.0.0.1:9/v1",
        "api_key": "test-key",
        "model": "glm-4.5-air",
    }
    base.update(overrides)
    return ChannelConfig(**base)


def _client(channel: ChannelConfig) -> OpenAICompatibleClient:
    # 构造 AsyncOpenAI 不产生网络请求；_chat_stream 在各测试中被替换为剧本桩
    return OpenAICompatibleClient(channel)


# ---------------------------------------------------------------------------
# 序列化层
# ---------------------------------------------------------------------------
def test_to_openai_default_omits_reasoning_content() -> None:
    msg = ChatMessage(role="assistant", content="结论", reasoning="思考过程")
    payload = msg.to_openai()
    assert "reasoning_content" not in payload


def test_to_openai_echo_carries_reasoning_content() -> None:
    msg = ChatMessage(role="assistant", content="结论", reasoning="思考过程")
    assert msg.to_openai(echo_reasoning=True)["reasoning_content"] == "思考过程"

    # 工具调用型 assistant 消息同样携带
    call = ToolCall(id="call_1", name="sh", arguments={"cmd": "id"})
    msg2 = ChatMessage(role="assistant", content="", tool_calls=[call], reasoning="要执行 id")
    payload2 = msg2.to_openai(echo_reasoning=True)
    assert payload2["reasoning_content"] == "要执行 id"
    assert payload2["tool_calls"][0]["function"]["name"] == "sh"

    # 历史 reasoning 缺失（压缩占位/旧数据）以空串占位，满足字段存在性校验
    msg3 = ChatMessage(role="assistant", content="压缩摘要", reduced=True)
    assert msg3.to_openai(echo_reasoning=True)["reasoning_content"] == ""


def test_to_openai_echo_never_touches_non_assistant() -> None:
    assert "reasoning_content" not in ChatMessage.user("hi").to_openai(echo_reasoning=True)
    tool_msg = ChatMessage.tool("call_1", "out").to_openai(echo_reasoning=True)
    assert "reasoning_content" not in tool_msg


# ---------------------------------------------------------------------------
# 客户端自动探测
# ---------------------------------------------------------------------------
def test_client_autodetects_echo_reasoning_on_400() -> None:
    channel = _channel()  # echo_reasoning=None
    client = _client(channel)
    calls: list[dict[str, Any]] = []

    async def fake_stream(
        kwargs: dict[str, Any],
        messages: list[ChatMessage],
        on_delta: Any,
        on_reasoning: Any,
    ) -> ModelResponse:
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError(
                "Error code: 400 - The `reasoning_content` in the thinking mode "
                "must be passed back to the API. (request_id: 70846fee)"
            )
        return ModelResponse(content="ok", usage=Usage(model_calls=1))

    client._chat_stream = fake_stream  # type: ignore[method-assign]
    messages = [
        ChatMessage.system("s"),
        ChatMessage(role="assistant", content="上一轮结论", reasoning="上一轮思考"),
        ChatMessage.user("继续"),
    ]

    resp = asyncio.run(client.chat(messages))
    assert resp.content == "ok"
    assert len(calls) == 2
    # 第一次请求未携带字段，重试请求 assistant 消息带上了 reasoning_content
    assert "reasoning_content" not in calls[0]["messages"][1]
    assert calls[1]["messages"][1]["reasoning_content"] == "上一轮思考"
    # 翻转在客户端内记忆：后续请求直接携带
    assert client._echo_reasoning is True


def test_client_explicit_false_keeps_original_error() -> None:
    channel = _channel(echo_reasoning=False)
    client = _client(channel)

    async def fake_stream(
        kwargs: dict[str, Any],
        messages: list[ChatMessage],
        on_delta: Any,
        on_reasoning: Any,
    ) -> ModelResponse:
        raise RuntimeError("Error code: 400 - reasoning_content must be passed back")

    client._chat_stream = fake_stream  # type: ignore[method-assign]
    with __import__("pytest").raises(RuntimeError, match="must be passed back"):
        asyncio.run(client.chat([ChatMessage.user("hi")]))


def test_client_forced_true_sends_field_from_start() -> None:
    channel = _channel(echo_reasoning=True)
    client = _client(channel)
    calls: list[dict[str, Any]] = []

    async def fake_stream(
        kwargs: dict[str, Any],
        messages: list[ChatMessage],
        on_delta: Any,
        on_reasoning: Any,
    ) -> ModelResponse:
        calls.append(kwargs)
        return ModelResponse(content="ok", usage=Usage(model_calls=1))

    client._chat_stream = fake_stream  # type: ignore[method-assign]
    asyncio.run(client.chat([ChatMessage(role="assistant", content="历史", reasoning="r"), ChatMessage.user("hi")]))
    assert calls[0]["messages"][0]["reasoning_content"] == "r"


def test_client_unrelated_400_does_not_flip() -> None:
    channel = _channel()
    client = _client(channel)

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
    assert client._echo_reasoning is None
