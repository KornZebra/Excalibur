"""flag 记录与格式校验内置工具：flag_submit。

"发现疑似 flag 立即 flag_submit"——本工具会：
1. 按题目 flag 模式（或默认 ``xxxx{...}``）校验格式；
2. 记录到 ``flags`` 表并触发前端刷新；
3. 返回格式判定结果，提醒模型核对后再声明解题完成。
"""

from __future__ import annotations

import re
from typing import Any

from ...constants import DEFAULT_FLAG_PATTERN
from ...models.types import ToolOutcome
from ...storage.attribution import infer_conversation_challenge
from ..context import ToolContext
from ..guard import soft_failure

#: 常见 flag 前缀（用于推断 format 字段）
_COMMON_PREFIXES = (
    "flag",
    "ctf",
    "ctfshow",
    "flag_is",
    "key",
    "picoctf",
    "hack",
    "hgame",
    "nssctf",
    "post",
    "dam",
)


def _extract_flags(text: str, pattern: str) -> list[str]:
    try:
        regex = re.compile(pattern)
    except re.error:
        regex = re.compile(DEFAULT_FLAG_PATTERN)
    found: list[str] = []
    for match in regex.finditer(text or ""):
        value = match.group(0) if match.groups() == () else (match.group(1) or match.group(0))
        if value not in found:
            found.append(value)
    return found


async def flag_submit(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    value = str(args.get("flag") or args.get("value") or "").strip()
    if not value:
        return ToolOutcome.error(
            soft_failure(
                "缺少 flag 参数。",
                tool="flag_submit",
                hint="把疑似 flag 原样传入（不要自行增删花括号）。",
            )
        )
    note = str(args.get("note") or "").strip()
    source = str(args.get("source") or "agent").strip()

    # 未显式绑定题目的会话：归属推断只用于 **flag 归属统计**（flags.challenge_id），
    # 不再绑定会话（conversations.challenge_id）——推断按首条消息子串匹配题名，
    # 会把无关会话误绑到题目上（黑板与 WP 随之串题）。
    challenge_id = ctx.challenge_id
    inferred_challenge_id: str | None = None
    if not challenge_id and ctx.conversation_id:
        try:
            conv = await ctx.repos.conversations.get(ctx.conversation_id)
            if conv:
                inferred_challenge_id = await infer_conversation_challenge(ctx.repos, conv)
        except Exception:  # noqa: BLE001 - 推断失败不影响 FLAG 记录
            inferred_challenge_id = None
    # flag 归属优先级：显式绑定 > 推断（仅统计维度，不影响黑板/工作区）
    attribution_challenge_id = challenge_id or inferred_challenge_id

    pattern = DEFAULT_FLAG_PATTERN
    challenge = None
    if challenge_id:
        challenge = await ctx.repos.challenges.get(challenge_id)
        if challenge and challenge.get("flagPattern"):
            pattern = str(challenge["flagPattern"])

    extracted = _extract_flags(value, pattern)
    validated = bool(extracted) or bool(re.fullmatch(pattern, value))
    fmt = ""
    if "{" in value and value.endswith("}"):
        fmt = value.split("{", 1)[0]

    # ---- FLAG 复核闭环（P2）：同一会话重复提交同一 flag 时明确拦下，防止模型
    # 把"重复提交"当"新进展"而伪报解题完成 ----
    try:
        prior = await ctx.repos.flags.list(conversation_id=ctx.conversation_id or "", limit=200) if ctx.conversation_id else []
    except Exception:  # noqa: BLE001 - 查重失败不阻断记录
        prior = []
    duplicates = [row for row in prior if str(row.get("value") or "") == value]
    if duplicates:
        first = duplicates[0]
        return ToolOutcome.error(
            soft_failure(
                f"该 flag 已在本会话提交过（记录 {first.get('id')}，来源 {first.get('source') or 'agent'}），"
                "重复提交不构成新进展。",
                tool="flag_submit",
                hint=(
                    "请用最简可复现命令重新核对该 flag 确实来自题目环境；"
                    "若平台判定未通过，应回到利用链继续排查，而不是再次提交同一值。"
                ),
            )
        )

    record = await ctx.repos.flags.add(
        value=value,
        conversation_id=ctx.conversation_id,
        challenge_id=attribution_challenge_id,
        fmt=fmt,
        validated=validated,
        source=source,
        meta={"note": note, "pattern": pattern, "extracted": extracted},
    )
    await ctx.notify(
        "progress",
        {
            "stage": "flag",
            "message": f"记录 flag：{value[:80]}",
            "validated": validated,
            "tool": "flag_submit",
            "value": value,
            "flagId": record["id"],
            "conversationId": ctx.conversation_id,
            "challengeId": attribution_challenge_id,
        },
    )

    if validated:
        body = (
            f"已记录 flag（格式校验通过）：`{value}`\n"
            f"- 前缀：{fmt or '(未识别)'}\n"
            f"- 校验模式：{pattern}\n"
            f"- 备注：{note or '(无)'}\n\n"
            "下一步：\n"
            "1) 用最简可复现命令再确认一次该 flag 确实由题目环境返回（证据链）；\n"
            "2) 把完整利用链 blackboard_upsert 落盘；\n"
            "3) 调用 report_generate 产出 writeup。"
        )
        if len(extracted) > 1:
            body += f"\n\n注意：本次文本中还识别到其他候选：{extracted}"
        return ToolOutcome.ok(body, flag=record["value"], validated=True)

    body = (
        f"{soft_failure('flag 格式未通过校验，但仍已记录以便回溯。', tool='flag_submit')}\n"
        f"- 提交值：`{value}`\n"
        f"- 期望模式：{pattern}\n"
        f"- 常见前缀：{', '.join(_COMMON_PREFIXES[:6])}…\n\n"
        "请核对：是否漏掉了花括号、是否把提示文字混入、是否只是 flag 片段（如只拿到前半段）。\n"
        '若确实是题目自定义格式，可先用 challenge_info(action=set, flag_pattern="你的正则") 更新题目元数据后重新提交。'
    )
    return ToolOutcome.error(body)


__all__ = ["flag_submit"]
