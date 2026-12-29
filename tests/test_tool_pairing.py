"""工具调用配对回归测试（assistant.tool_calls ↔ role=tool）。

复现并覆盖线上真实出现过的两类 DeepSeek/OpenAI 兼容接口 400：

1. ``Messages with role 'tool' must be a response to a preceding message with 'tool_calls'``
   —— 历史窗口按条数截断落在工具调用块中间（窗口首条是 tool），或上下文压缩把并行
   tool 结果拆成独立块后丢弃了前驱 assistant；
2. ``An assistant message with 'tool_calls' must be followed by tool messages ...``
   —— 运行在工具执行途中被取消/中断/进程退出，assistant.tool_calls 悬空，下一次
   请求（带新 user 消息）直接 400。
"""

from __future__ import annotations

from ctfagent.agent.context import (
    MISSING_TOOL_RESULT,
    ContextPolicy,
    _into_blocks,
    build_context,
    compress_messages,
    repair_tool_pairing,
)
from ctfagent.models.types import ChatMessage, ModelResponse, ToolCall

from .conftest import FakeModel, text_step, wait_task_done, wait_until


def _assert_valid_pairing(messages: list[ChatMessage]) -> None:
    """断言序列满足 OpenAI/DeepSeek 的 tool_calls ↔ tool 配对要求。"""
    index = 0
    total = len(messages)
    while index < total:
        message = messages[index]
        assert message.role != "tool", f"第 {index} 条是孤立 tool 消息（前驱不是 assistant.tool_calls）"
        if message.role == "assistant" and message.tool_calls:
            expected = [call.id for call in message.tool_calls]
            got: list[str] = []
            index += 1
            while index < total and messages[index].role == "tool":
                got.append(messages[index].tool_call_id or "")
                index += 1
            assert got == expected, f"assistant.tool_calls={expected} 的 tool 结果={got}"
            continue
        index += 1


def _tool_round(call_ids: list[str]) -> list[ChatMessage]:
    calls = [ToolCall(id=cid, name="bash", arguments={}) for cid in call_ids]
    return [
        ChatMessage.assistant("", calls),
        *[ChatMessage.tool(cid, f"result {cid}", name="bash") for cid in call_ids],
    ]


# ---------------------------------------------------------------------------
# 1. 历史窗口截断落在工具调用块中间
# ---------------------------------------------------------------------------
async def test_to_chat_messages_window_starts_without_orphan_tool(runtime):
    repos = runtime.repos
    conversation = await repos.conversations.create(title="window")
    cid = conversation["id"]
    await repos.messages.append(cid, ChatMessage.user("开始"))
    for i in range(6):
        for message in _tool_round([f"c{i}a", f"c{i}b"]):
            await repos.messages.append(cid, message)

    # 总数 1 + 18 = 19；limit=4 会让窗口恰好落在某个工具块中间
    for limit in range(2, 12):
        history = await repos.messages.to_chat_messages(cid, limit=limit)
        _assert_valid_pairing(history)
        # 首条不能是孤立 tool；窗口应把其所属的 assistant 一并带回来
        assert history[0].role != "tool", f"limit={limit} 时历史以孤立 tool 开头"
        if history[0].role == "assistant" and history[0].tool_calls:
            first_ids = [c.id for c in history[0].tool_calls]
            assert [m.tool_call_id for m in history[1 : 1 + len(first_ids)]] == first_ids


# ---------------------------------------------------------------------------
# 2. 悬空 assistant.tool_calls（取消/中断/进程退出遗留）
# ---------------------------------------------------------------------------
def test_build_context_repairs_dangling_tool_calls_and_orphan_tool():
    history = [
        ChatMessage.tool("orphan", "没有前驱的孤立结果"),
        ChatMessage.assistant(
            "上一轮输出",
            [ToolCall(id="c1", name="bash", arguments={}), ToolCall(id="c2", name="read_file", arguments={})],
        ),
        ChatMessage.tool("c1", "已执行的结果"),
        ChatMessage.user("继续，找到最终flag"),
    ]

    context = build_context(system_prompt="sys", history=history)

    _assert_valid_pairing(context)
    roles = [(m.role, m.tool_call_id) for m in context]
    assert roles == [
        ("system", None),
        ("assistant", None),
        ("tool", "c1"),
        ("tool", "c2"),
        ("user", None),
    ]
    assert context[2].content == "已执行的结果"
    assert context[3].content == MISSING_TOOL_RESULT
    assert context[4].content == "继续，找到最终flag"
    # 幂等：再修一次不变
    assert [m.role for m in repair_tool_pairing(context)] == [m.role for m in context]


def test_repair_drops_tool_without_matching_call_id():
    history = [
        ChatMessage.assistant("", [ToolCall(id="c1", name="bash", arguments={})]),
        ChatMessage.tool("c1", "ok"),
        ChatMessage.tool("ghost", "不属于任何调用"),
        ChatMessage.user("next"),
    ]
    repaired = repair_tool_pairing(history)
    _assert_valid_pairing(repaired)
    assert [m.role for m in repaired] == ["assistant", "tool", "user"]


# ---------------------------------------------------------------------------
# 3. 上下文压缩：并行 tool 结果必须与 assistant 同块、同生共死
# ---------------------------------------------------------------------------
def test_into_blocks_groups_all_parallel_tool_results():
    messages = [
        ChatMessage.system("sys"),
        ChatMessage.user("go"),
        *[
            ChatMessage.assistant(
                "", [ToolCall(id="a", name="bash"), ToolCall(id="b", name="read_file")]
            ),
            ChatMessage.tool("a", "ra"),
            ChatMessage.tool("b", "rb"),
        ],
        ChatMessage.assistant("done"),
    ]
    blocks = _into_blocks(messages)
    assert [[m.role for m in block] for block in blocks] == [
        ["system"],
        ["user"],
        ["assistant", "tool", "tool"],
        ["assistant"],
    ]


def test_compress_messages_preserves_tool_pairing_for_parallel_calls():
    calls = [ToolCall(id="a", name="bash"), ToolCall(id="b", name="read_file")]
    messages = [ChatMessage.system("sys")]
    for i in range(20):
        messages.append(ChatMessage.user(f"第 {i} 轮"))
        messages.append(ChatMessage.assistant("", calls))
        messages.append(ChatMessage.tool("a", "x" * 3000))
        messages.append(ChatMessage.tool("b", "y" * 3000))

    compressed = compress_messages(messages, target_tokens=2500, policy=ContextPolicy())
    _assert_valid_pairing(compressed)
    # 系统提示词与最后一条 user 消息仍在，且 user 在所有被保留块之前（时间顺序不乱）
    assert compressed[0].role == "system"
    user_positions = [i for i, m in enumerate(compressed) if m.role == "user"]
    assert user_positions and compressed[user_positions[-1]].content == "第 19 轮"
    assert user_positions[-1] < len(compressed) - 1


# ---------------------------------------------------------------------------
# 4. 真实运行路径：取消 / 中断跳过剩余工具调用后仍保持配对
# ---------------------------------------------------------------------------
async def test_cancel_mid_tool_batch_persists_placeholder_results(client, runtime):
    create = await client.post("/api/conversations", json={"title": "cancel-pair"})
    cid = create.json()["conversation"]["id"]
    model: FakeModel = runtime.model
    model.push(
        ModelResponse(
            content="",
            tool_calls=[
                ToolCall(id="call_slow", name="slow_tool", arguments={}),
                ToolCall(id="call_after", name="noop", arguments={}),
            ],
            finish_reason="tool_calls",
        )
    )

    await client.post(f"/api/conversations/{cid}/messages", json={"text": "初始任务"})
    await wait_until(lambda: any(r.tool_name == "slow_tool" for r in runtime.execution_service.active_records()))
    await client.post(f"/api/conversations/{cid}/cancel", json={"mode": "hard"})
    await wait_task_done(runtime, cid)

    # 落库历史必须成对：assistant(2 calls) 后跟 2 条 tool 结果（未执行的 call_after 为占位）
    history = await runtime.repos.messages.to_chat_messages(cid)
    _assert_valid_pairing(history)
    tool_rows = [m for m in history if m.role == "tool"]
    assert {m.tool_call_id for m in tool_rows} == {"call_slow", "call_after"}
    placeholder = next(m for m in tool_rows if m.tool_call_id == "call_after")
    assert placeholder.content == MISSING_TOOL_RESULT

    # 取消后再发新消息（真实故障现场）：下一次模型请求必须是合法配对
    model.push(text_step("继续后的结论"))
    resp = await client.post(f"/api/conversations/{cid}/messages", json={"text": "继续"})
    assert resp.json()["status"] == "running"
    await wait_task_done(runtime, cid)
    request = model.requests[-1]
    assistant_idx = next(i for i, m in enumerate(request) if m["role"] == "assistant" and m.get("tool_calls"))
    call_ids = [tc["id"] for tc in request[assistant_idx]["tool_calls"]]
    following = request[assistant_idx + 1 : assistant_idx + 1 + len(call_ids)]
    assert [m["role"] for m in following] == ["tool"] * len(call_ids)
    assert [m["tool_call_id"] for m in following] == call_ids


async def test_interrupt_mid_tool_batch_keeps_pairing_before_steering_injection(client, runtime):
    create = await client.post("/api/conversations", json={"title": "interrupt-pair"})
    cid = create.json()["conversation"]["id"]
    model: FakeModel = runtime.model
    model.push(
        ModelResponse(
            content="",
            tool_calls=[
                ToolCall(id="call_slow", name="slow_tool", arguments={}),
                ToolCall(id="call_after", name="noop", arguments={}),
            ],
            finish_reason="tool_calls",
        )
    )
    model.push(text_step("带引导的结论"))

    await client.post(f"/api/conversations/{cid}/messages", json={"text": "初始任务"})
    await wait_until(lambda: any(r.tool_name == "slow_tool" for r in runtime.execution_service.active_records()))

    # 运行中发送并强制中断当前轮
    steer = await client.post(
        f"/api/conversations/{cid}/messages", json={"text": "改个方向", "interrupt": True}
    )
    assert steer.json()["status"] == "queued"
    assert steer.json()["interrupt"] is True
    await wait_task_done(runtime, cid)

    # 第二次模型请求：assistant(2 calls) → 2 条 tool 结果（含占位）→ user 引导消息
    request = model.requests[-1]
    assistant_idx = next(i for i, m in enumerate(request) if m["role"] == "assistant" and m.get("tool_calls"))
    call_ids = [tc["id"] for tc in request[assistant_idx]["tool_calls"]]
    following = request[assistant_idx + 1 : assistant_idx + 1 + len(call_ids)]
    assert [m["role"] for m in following] == ["tool"] * len(call_ids)
    assert [m["tool_call_id"] for m in following] == call_ids
    after = request[assistant_idx + 1 + len(call_ids)]
    assert after["role"] == "user" and "改个方向" in after["content"]
    # 落库历史同样成对
    _assert_valid_pairing(await runtime.repos.messages.to_chat_messages(cid))
