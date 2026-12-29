"""会话 / FLAG 与题目的归属推断与历史回填。

问题背景
--------
用户常把题面直接贴进「新会话」开始解题，而不先在下拉框绑定题目。此时
``conversations.challenge_id`` 与 ``flags.challenge_id`` 均为 NULL，导致
``ChallengeRepo.list_with_status()`` 按题目维度统计的「已解答题数」与
数据看板「解题成功率」恒为 0%，即便已捕获多个 FLAG。

本模块提供**保守、确定性**的归属推断：

1. 会话 ID 恰为某题目 ID（历史导入题面时曾直接用会话 ID 作题目 ID）；
2. 会话标题精确等于某题目 ID / 题名；
3. 首条用户消息包含某题目的非空 target 地址或完整题名。

同名题目（不同赛事/不同环境复用同一题名）只在 target 地址能唯一指向时归因，
否则放弃，避免把一次解题重复算到多道题上。回填只写 ``challenge_id IS NULL``
的记录，幂等且不会覆盖用户显式绑定的关系。
"""

from __future__ import annotations

import logging
from typing import Any

from .db import Database

logger = logging.getLogger(__name__)


def _norm(text: Any) -> str:
    return " ".join(str(text or "").strip().lower().split())


def _unique_or_target_match(candidates: list[dict[str, Any]], sample: str) -> str | None:
    """从候选中按 target 地址消歧；仍不唯一则返回 None，宁缺勿滥。"""
    if len(candidates) == 1:
        return str(candidates[0]["id"])
    sample_l = _norm(sample)
    hits = [
        c
        for c in candidates
        if _norm(c.get("target")) and _norm(c.get("target")) in sample_l
    ]
    return str(hits[0]["id"]) if len(hits) == 1 else None


def infer_challenge_id(
    *,
    conversation_id: str = "",
    title: str = "",
    sample_text: str = "",
    challenges: list[dict[str, Any]],
) -> str | None:
    """按确定性线索推断会话所属题目；无法唯一确定时返回 ``None``。

    ``challenges`` 元素至少含 ``id``，建议含 ``name`` 与 ``target``（兼容
    ``ChallengeRepo.list()`` 的归一化字段与数据库原始行）。
    """
    by_id = {str(c.get("id") or ""): c for c in challenges if c.get("id")}
    title_n, sample_n = _norm(title), _norm(sample_text)

    # ① 会话 ID 本身就是题目 ID
    if conversation_id and conversation_id in by_id:
        return conversation_id

    # ② 标题精确命中题目 ID 或题名
    if title_n:
        if title_n in by_id:
            return title_n
        hits = [c for c in challenges if _norm(c.get("name")) == title_n]
        resolved = _unique_or_target_match(hits, sample_n)
        if resolved:
            return resolved

    if sample_n:
        # ③ 首条消息包含唯一 target 地址
        target_hits = [
            c
            for c in challenges
            if _norm(c.get("target")) and _norm(c.get("target")) in sample_n
        ]
        if len(target_hits) == 1:
            return str(target_hits[0]["id"])

        # ④ 首条消息包含完整题名（唯一命中，或用 target 消歧）
        name_hits = [
            c
            for c in challenges
            if len(_norm(c.get("name"))) >= 3 and _norm(c.get("name")) in sample_n
        ]
        if name_hits:
            return _unique_or_target_match(name_hits, sample_n)

    return None


async def infer_conversation_challenge(
    repos: Any, conversation: dict[str, Any]
) -> str | None:
    """依据会话标题与首条用户消息推断题目；已显式绑定时直接返回既有绑定。"""
    existing = conversation.get("challengeId") or conversation.get("challenge_id")
    if existing:
        return str(existing)
    cid = str(conversation.get("id") or conversation.get("conversationId") or "")
    challenges = await repos.challenges.list(limit=500)
    first: dict[str, Any] | None = None
    if cid:
        first = await repos.db.fetchone(
            "SELECT content FROM messages WHERE conversation_id=? AND role='user' "
            "ORDER BY seq ASC LIMIT 1",
            (cid,),
        )
    return infer_challenge_id(
        conversation_id=cid,
        title=str(conversation.get("title") or ""),
        sample_text=str((first or {}).get("content") or ""),
        challenges=challenges,
    )


async def backfill_challenge_attribution(db: Database) -> dict[str, int]:
    """幂等回填历史会话与 FLAG 的 ``challenge_id``；仅补 NULL，不覆盖显式绑定。

    返回 ``{"conversations": n, "flags": m}``。失败时由调用方记录日志并继续启动，
    不阻断服务。
    """
    challenges: list[dict[str, Any]] = await db.fetchall(
        "SELECT id, name, target FROM challenges"
    )
    if not challenges:
        return {"conversations": 0, "flags": 0}

    convs: list[dict[str, Any]] = await db.fetchall(
        "SELECT id, title, challenge_id FROM conversations"
    )
    first_messages: dict[str, str] = {}
    for row in await db.fetchall(
        "SELECT conversation_id, content FROM messages m WHERE role='user' "
        "AND seq = (SELECT MIN(seq) FROM messages m2 WHERE m2.conversation_id = m.conversation_id "
        "           AND m2.role = 'user')"
    ):
        first_messages[str(row["conversation_id"])] = str(row.get("content") or "")

    conv_map: dict[str, str] = {}
    bound_convs = 0
    for conv in convs:
        cid = str(conv["id"])
        if conv.get("challenge_id"):
            conv_map[cid] = str(conv["challenge_id"])
            continue
        inferred = infer_challenge_id(
            conversation_id=cid,
            title=str(conv.get("title") or ""),
            sample_text=first_messages.get(cid, ""),
            challenges=challenges,
        )
        if inferred:
            await db.execute(
                "UPDATE conversations SET challenge_id=? WHERE id=? AND challenge_id IS NULL",
                (inferred, cid),
            )
            conv_map[cid] = inferred
            bound_convs += 1

    bound_flags = 0
    for flag in await db.fetchall(
        "SELECT id, conversation_id, challenge_id FROM flags WHERE challenge_id IS NULL"
    ):
        cid = str(flag.get("conversation_id") or "")
        target_challenge = conv_map.get(cid)
        if not target_challenge:
            conv = next((c for c in convs if str(c["id"]) == cid), None)
            if conv is not None:
                target_challenge = infer_challenge_id(
                    conversation_id=cid,
                    title=str(conv.get("title") or ""),
                    sample_text=first_messages.get(cid, ""),
                    challenges=challenges,
                )
        if target_challenge:
            await db.execute(
                "UPDATE flags SET challenge_id=? WHERE id=? AND challenge_id IS NULL",
                (target_challenge, str(flag["id"])),
            )
            bound_flags += 1

    if bound_convs or bound_flags:
        logger.info(
            "题目归属回填：绑定会话 %d 条、FLAG %d 条",
            bound_convs,
            bound_flags,
        )
    return {"conversations": bound_convs, "flags": bound_flags}


__all__ = [
    "backfill_challenge_attribution",
    "infer_challenge_id",
    "infer_conversation_challenge",
]
