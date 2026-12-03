"""P1-8：写回纪律（confidence / evidence）+ 压缩 pin。

验收（对应方案 §3.6）：
1. confidence 落库并可读回；未知值降级为 observed；
2. 渲染时只有 inferred 加标记（observed 保持原格式，避免历史输出漂移）；
3. 压缩时账本事实按原文 pin 住，不因摘要化失真；
4. 只有 inferred 支撑的方向不能判 verified，补一条 observed 后放行。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ctfagent.agent.context import compress_messages
from ctfagent.config import AppConfig
from ctfagent.models.types import ChatMessage
from ctfagent.state.ideas import IdeaService
from ctfagent.state.memory import (
    CONFIDENCE_INFERRED,
    CONFIDENCE_OBSERVED,
    MemoryService,
    coerce_confidence,
)
from ctfagent.state.renderer import _memory_line
from ctfagent.storage import db as db_module
from ctfagent.storage.db import Database
from ctfagent.storage.repos import Repos
from ctfagent.tools.builtin.idea_tools import _inferred_only_blocker
from ctfagent.tools.context import ToolContext

pytestmark = pytest.mark.asyncio

CHALLENGE = "chal_conf"


async def _repos(tmp_path: Path) -> tuple[Database, Repos, str]:
    config = AppConfig(db_path=str(tmp_path / "discipline.db"))
    database = Database(config.database_path)
    await database.connect()
    repos = Repos(database)
    challenge = await repos.challenges.upsert({"name": "写回纪律测试题", "target": "http://t/login"})
    challenge_id = str(challenge["id"])
    return database, repos, challenge_id


# ----------------------------------------------------------------------
# 1. 落库与归一化
# ----------------------------------------------------------------------
async def test_memory_persists_confidence_and_evidence(tmp_path: Path) -> None:
    database, repos, challenge_id = await _repos(tmp_path)
    try:
        service = MemoryService(repos)
        memory = await service.write(
            challenge_id,
            "fact",
            "/login 的 u 参数走预编译（单引号未触发报错）",
            confidence=CONFIDENCE_OBSERVED,
            evidence="curl -s 'http://t/login?u=%27' → 200，页面无 SQL 报错",
        )
        assert memory["confidence"] == CONFIDENCE_OBSERVED
        assert "curl" in memory["evidence"]

        inferred = await service.write(
            challenge_id, "fact", "版本号匹配 CVE-2021-41773，可能存在路径穿越",
            confidence=CONFIDENCE_INFERRED,
        )
        assert inferred["confidence"] == CONFIDENCE_INFERRED

        # 读回路径（list / get）都要带这两列，否则渲染与压缩拿不到
        listed = await repos.memories.list(challenge_id, limit=10)
        assert {m["confidence"] for m in listed} == {CONFIDENCE_OBSERVED, CONFIDENCE_INFERRED}
        fetched = await repos.memories.get(memory["id"])
        assert fetched is not None and fetched["confidence"] == CONFIDENCE_OBSERVED
    finally:
        await database.close()


async def test_unknown_confidence_falls_back_to_observed() -> None:
    assert coerce_confidence("") == CONFIDENCE_OBSERVED
    assert coerce_confidence("maybe") == CONFIDENCE_OBSERVED
    assert coerce_confidence("INFERRED") == CONFIDENCE_INFERRED


# ----------------------------------------------------------------------
# 2. 渲染标记
# ----------------------------------------------------------------------
async def test_renderer_marks_only_inferred() -> None:
    observed, _ = _memory_line({"kind": "fact", "summary": "拿到 shell", "confidence": "observed"})
    inferred, _ = _memory_line(
        {"kind": "fact", "summary": "可能存在路径穿越", "confidence": "inferred"}
    )
    legacy, _ = _memory_line({"kind": "fact", "summary": "旧记录没有 confidence 列"})

    assert "推断" not in observed
    assert "推断" in inferred
    assert "推断" not in legacy, "旧数据默认 observed，不能被误标成推断"


# ----------------------------------------------------------------------
# 3. 压缩 pin
# ----------------------------------------------------------------------
async def test_compression_pins_ledger_facts() -> None:
    messages = [
        ChatMessage.system("你是 CTF Worker"),
        ChatMessage.user("开始解题"),
        ChatMessage.assistant("我先侦察"),
        ChatMessage.tool("c1", "x" * 400, name="bash"),
        ChatMessage.user("继续"),
    ]
    pins = [
        "[观测] /login 的 u 参数走预编译（证据：curl → 200 无报错）",
        "[已排除] /backup/ 返回 404",
    ]
    compressed = compress_messages(
        messages, target_tokens=50, summary="模型摘要（可能失真）", pins=pins
    )
    header = compressed[0].content or ""
    assert "已确认事实（原文保留" in header
    for pin in pins:
        assert pin in header, f"pin 行在压缩后丢失：{pin}"
    # 原文精度必须保住，而不是只剩摘要
    assert "预编译" in header and "404" in header


# ----------------------------------------------------------------------
# 4. inferred 不能支撑 verified
# ----------------------------------------------------------------------
def _ctx(config: AppConfig, repos: Repos, challenge_id: str, run_id: str = "run_1") -> ToolContext:
    return ToolContext(
        config=config,
        repos=repos,
        registry=None,  # type: ignore[arg-type]
        execution_service=None,  # type: ignore[arg-type]
        conversation_id="conv_1",
        run_id=run_id,
        challenge_id=challenge_id,
    )


async def test_verified_blocked_when_only_inferred(tmp_path: Path) -> None:
    database, repos, challenge_id = await _repos(tmp_path)
    try:
        config = AppConfig(db_path=str(tmp_path / "discipline.db"))
        service = MemoryService(repos)
        inferred = await service.write(
            challenge_id,
            "fact",
            "版本号匹配 CVE-2021-41773，可能存在路径穿越",
            confidence=CONFIDENCE_INFERRED,
        )
        idea, _ = await IdeaService(repos).upsert(challenge_id, "在 /cgi-bin 尝试路径穿越读 /etc/passwd")
        await repos.ideas.add_sources(str(idea["id"]), challenge_id, [str(inferred["id"])])

        blocker = await _inferred_only_blocker(
            _ctx(config, repos, challenge_id), challenge_id, str(idea["id"])
        )
        assert blocker is not None
        assert "observed" in blocker
    finally:
        await database.close()


async def test_verified_allowed_once_observed_exists(tmp_path: Path) -> None:
    database, repos, challenge_id = await _repos(tmp_path)
    try:
        config = AppConfig(db_path=str(tmp_path / "discipline.db"))
        service = MemoryService(repos)
        inferred = await service.write(
            challenge_id, "fact", "可能存在路径穿越", confidence=CONFIDENCE_INFERRED
        )
        observed = await service.write(
            challenge_id,
            "fact",
            "/cgi-bin/.%2e/ 读到了 /etc/passwd 首行",
            confidence=CONFIDENCE_OBSERVED,
            evidence="curl --path-as-is http://t/cgi-bin/.%2e/etc/passwd → root:x:0:0",
        )
        idea, _ = await IdeaService(repos).upsert(challenge_id, "在 /cgi-bin 尝试路径穿越读 /etc/passwd")
        await repos.ideas.add_sources(
            str(idea["id"]), challenge_id, [str(inferred["id"]), str(observed["id"])]
        )
        blocker = await _inferred_only_blocker(
            _ctx(config, repos, challenge_id), challenge_id, str(idea["id"])
        )
        assert blocker is None
    finally:
        await database.close()


# ----------------------------------------------------------------------
# 5. 迁移 12 可升可回滚
# ----------------------------------------------------------------------
async def test_migration_12_up_and_rollback(tmp_path: Path) -> None:
    database, _repos_obj, _cid = await _repos(tmp_path)
    try:
        columns = {row["name"] for row in await database.fetchall("PRAGMA table_info(memories)")}
        assert {"confidence", "evidence"} <= columns

        rollback = db_module.load_migration_sql(12, rollback=True)
        for statement in [s.strip() for s in rollback.split(";") if s.strip()]:
            await database.execute(statement)
        columns_after = {row["name"] for row in await database.fetchall("PRAGMA table_info(memories)")}
        assert "confidence" not in columns_after
    finally:
        await database.close()
