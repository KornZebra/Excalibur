"""对话历史规范化：修复 ``assistant.tool_calls`` 与 ``role=tool`` 的配对关系。

OpenAI 兼容接口（DeepSeek 等）对消息序列有硬约束：

- 每条 ``role=tool`` 消息必须紧跟在包含其 ``tool_call_id`` 的 ``assistant.tool_calls`` 之后；
- 每个 ``assistant.tool_calls`` 之后必须紧跟覆盖全部 ``tool_call_id`` 的 ``tool`` 消息。

持久化历史可能因以下原因不满足约束，直接发给模型会 400：

1. 历史窗口按条数截断落在工具调用块中间 → 窗口头部出现孤立 tool 消息；
2. 运行在工具执行途中被取消 / 中断 / 进程退出 → assistant.tool_calls 缺少 tool 结果；
3. 运行中引导（Steering）消息入队即落库，其 seq 落在 assistant.tool_calls 与工具结果之间；
4. 上下文压缩错误拆块（分块逻辑已修，此处兜底）。

本模块独立于 storage / agent 两层，供 ``MessageRepo.to_chat_messages`` 与
``agent.context.build_context`` 共用。
"""

from __future__ import annotations

from .types import ChatMessage

#: 工具调用因运行被取消/中断/进程退出而没有返回结果时，回填给模型的占位结果。
MISSING_TOOL_RESULT = (
    "[工具未返回结果] 上一轮运行在工具执行完成前被中断或取消，该调用没有产生结果；"
    "如仍需该信息请重新调用该工具。"
)


def repair_tool_pairing(messages: list[ChatMessage]) -> list[ChatMessage]:
    """修复 ``assistant.tool_calls`` 与 ``role=tool`` 的配对关系（幂等，不修改入参）。

    处理规则：
    - assistant.tool_calls 的 tool 结果（即使被引导 user 消息隔开）收拢到 assistant 之后，
      按 tool_calls 顺序排列；被隔开的非 tool 消息顺延到结果之后，保持「先工具结果、后引导」；
    - 缺失的 tool 结果补 :data:`MISSING_TOOL_RESULT` 占位结果；
    - 孤立 / 重复 / 不属于任何调用的 tool 消息丢弃。
    """
    result: list[ChatMessage] = []
    index = 0
    total = len(messages)
    while index < total:
        message = messages[index]
        if message.role == "assistant" and message.tool_calls:
            result.append(message)
            index += 1
            call_ids = [call.id for call in message.tool_calls]
            pending = set(call_ids)
            replies: dict[str, ChatMessage] = {}
            deferred: list[ChatMessage] = []
            # 向后收集本块的 tool 结果：遇到下一个 assistant 或结果收齐即停；
            # 期间夹着的非 tool 消息（如入队即落库的引导消息）暂存，结果之后原样放回。
            while index < total and pending:
                nxt = messages[index]
                if nxt.role == "assistant":
                    break
                if nxt.role == "tool":
                    call_id = nxt.tool_call_id or ""
                    if call_id in pending:
                        replies[call_id] = nxt
                        pending.discard(call_id)
                    index += 1
                    continue
                deferred.append(nxt)
                index += 1
            # 结果收齐后紧跟的多余 tool 消息（重复/不匹配）一并吞掉
            while index < total and messages[index].role == "tool":
                nxt = messages[index]
                call_id = nxt.tool_call_id or ""
                if call_id in call_ids and call_id not in replies:
                    replies[call_id] = nxt
                index += 1
            for call_id in call_ids:
                reply = replies.get(call_id)
                if reply is None:
                    call = next(c for c in message.tool_calls if c.id == call_id)
                    reply = ChatMessage.tool(call.id, MISSING_TOOL_RESULT, name=call.name)
                result.append(reply)
            result.extend(deferred)
            continue
        if message.role == "tool":
            # 孤立 tool 消息：前驱不是包含它的 assistant.tool_calls → 丢弃
            index += 1
            continue
        result.append(message)
        index += 1
    return result


__all__ = ["MISSING_TOOL_RESULT", "repair_tool_pairing"]
