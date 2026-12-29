"""数据看板解题成功率与题目归属回填回归测试。

复现场景：用户把题面贴进「新会话」解题并捕获 FLAG，但没有在下拉框绑定题目，
导致 conversations/flags 的 challenge_id 全为 NULL，看板成功率恒为 0%。
"""

from __future__ import annotations

import pytest

from ctfagent.models.types import ChatMessage
from ctfagent.storage.attribution import (
    backfill_challenge_attribution,
    infer_challenge_id,
)
from ctfagent.tools.builtin.flags import flag_submit
from ctfagent.tools.context import ToolContext


def test_infer_challenge_id_by_conversation_id_and_title() -> None:
    challenges = [
        {"id": "kyber-drift", "name": "kyber-drift", "target": "http://a/"},
        {"id": "janus-web", "name": "Janus · 双面库", "target": "http://b/"},
    ]
    assert (
        infer_challenge_id(
            conversation_id="janus-web", title="其他标题", challenges=challenges
        )
        == "janus-web"
    )
    assert (
        infer_challenge_id(
            conversation_id="conv_1", title="Janus · 双面库", challenges=challenges
        )
        == "janus-web"
    )
    assert infer_challenge_id(title="完全无关会话", challenges=challenges) is None


def test_infer_challenge_id_disambiguates_duplicate_names_by_target() -> None:
    challenges = [
        {"id": "carryover", "name": "Carryover · 参数残留", "target": "http://web-aaa/"},
        {"id": "chromeleon-web02", "name": "Carryover · 参数残留", "target": ""},
    ]
    sample = "Carryover · 参数残留\nWEB\n环境 http://web-aaa/ 找到 flag"
    assert (
        infer_challenge_id(
            conversation_id="conv_x", title="Carryover · 参数残留",
            sample_text=sample, challenges=challenges,
        )
        == "carryover"
    )
    # 无 target 线索时同名题目不猜测，避免重复计数
    assert (
        infer_challenge_id(
            conversation_id="conv_x", title="Carryover · 参数残留",
            sample_text="Carryover · 参数残留\nWEB", challenges=challenges,
        )
        is None
    )


@pytest.mark.asyncio
async def test_backfill_makes_dashboard_success_rate_nonzero(client, runtime) -> None:
    repos = runtime.repos
    db = repos.db
    await repos.challenges.upsert(
        {"id": "chal-a", "name": "Alpha", "target": "http://alpha/"}
    )
    await repos.challenges.upsert(
        {"id": "chal-b", "name": "Beta", "target": "http://beta/"}
    )
    conv_a = await repos.conversations.create(title="Alpha")
    conv_b = await repos.conversations.create(title="Beta")
    await repos.messages.append(conv_a["id"], ChatMessage.user("Alpha\nCRYPTO\nhttp://alpha/"))
    await repos.messages.append(conv_b["id"], ChatMessage.user("Beta\nPWN\nhttp://beta/"))
    await repos.flags.add(value="flag{alpha}", conversation_id=conv_a["id"])
    await repos.flags.add(value="flag{beta}", conversation_id=conv_b["id"])

    # 回填前：题目维度已解答为 0 → 成功率 0%（复现线上 bug）
    before = await client.get("/api/stats/dashboard")
    assert before.status_code == 200
    tb = before.json()["totals"]
    assert tb["challenges"] == 2
    assert tb["solved"] == 2
    assert tb["solvedByChallenge"] == 0
    assert tb["successRate"] == 0.0

    result = await backfill_challenge_attribution(db)
    assert result["conversations"] == 2
    assert result["flags"] == 2
    # 幂等：再次回填不再改动任何行
    assert await backfill_challenge_attribution(db) == {"conversations": 0, "flags": 0}

    after = await client.get("/api/stats/dashboard")
    assert after.status_code == 200
    ta = after.json()["totals"]
    assert ta["challenges"] == 2
    assert ta["solved"] == 2
    assert ta["solvedByChallenge"] == 2
    assert ta["successRate"] == 1.0
    assert after.json()["status"]["solved"] == 2


@pytest.mark.asyncio
async def test_flag_submit_binds_challenge_for_unbound_conversation(runtime) -> None:
    repos = runtime.repos
    await repos.challenges.upsert(
        {"id": "chal-x", "name": "X-CHAL", "target": "http://x-chal/"}
    )
    conv = await repos.conversations.create(title="X-CHAL")
    await repos.messages.append(
        conv["id"], ChatMessage.user("X-CHAL\nMISC\nhttp://x-chal/ 找 flag")
    )
    ctx = ToolContext(
        config=runtime.config,
        repos=repos,
        registry=runtime.registry,
        execution_service=runtime.execution_service,
        conversation_id=conv["id"],
        challenge_id=None,
    )
    outcome = await flag_submit({"flag": "flag{x-chal-done}"}, ctx)
    assert outcome.ok
    flags = await repos.flags.list(conversation_id=conv["id"])
    assert len(flags) == 1
    # 归属推断仍写 flags.challenge_id（统计维度）
    assert flags[0]["challengeId"] == "chal-x"
    # 会话隔离（2026-12-29 修订）：推断**不再绑定会话**——误绑会让黑板与 WP 串题
    updated = await repos.conversations.get(conv["id"])
    assert updated is not None and updated["challengeId"] is None
