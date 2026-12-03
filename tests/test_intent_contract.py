"""意图契约 v2 + 确定性去重（P0-3）。

覆盖：
1. 契约必填字段的拒绝/放行（``strict`` 开关）；
2. 同义不同措辞被确定性去重（≥ 阈值不再新建，返回已有方向）；
3. 中等相似 → 允许新建但强制记血缘（复核关系）；
4. 旧数据（无契约字段）兼容：不阻塞新声明；
5. 不同资产的相似方向不算重复（避免跨入口误判）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ctfagent.config import AppConfig
from ctfagent.observer.detector import similarity
from ctfagent.state.ideas import IdeaService, IdeaStatus, IdeaTransitionError
from ctfagent.storage.db import Database
from ctfagent.storage.repos import Repos

REPO_ROOT = Path(__file__).resolve().parents[1]

CONTRACT = dict(
    hypothesis="参数被直接拼进 SQL 语句",
    verify_method="curl -d 'u=admin'\\'' OR 1=1--' http://t/login",
    expected_evidence="返回 200 且出现 welcome admin",
)


async def _service(tmp_path: Path):
    db = Database(tmp_path / "contract.db")
    await db.connect()
    return db, IdeaService(Repos(db))


# ---------------------------------------------------------------------------
# 1. 契约校验
# ---------------------------------------------------------------------------
async def test_strict_rejects_missing_contract(tmp_path: Path) -> None:
    db, service = await _service(tmp_path)
    try:
        with pytest.raises(IdeaTransitionError) as exc:
            await service.upsert_contract("ch1", "尝试 /login 的 SQL 注入", strict=True)
        message = str(exc.value)
        assert "hypothesis" in message and "verify_method" in message
        assert "expected_evidence" in message
    finally:
        await db.close()


async def test_lenient_mode_records_missing_fields(tmp_path: Path) -> None:
    db, service = await _service(tmp_path)
    try:
        result = await service.upsert_contract(
            "ch1", "尝试 /login 的 SQL 注入", strict=False, hypothesis="参数拼接"
        )
        assert result.created
        assert result.missing_fields == ("verify_method", "expected_evidence")
    finally:
        await db.close()


async def test_full_contract_is_persisted(tmp_path: Path) -> None:
    db, service = await _service(tmp_path)
    try:
        result = await service.upsert_contract(
            "ch1", "尝试 /login 的 SQL 注入", asset="t/login", **CONTRACT
        )
        assert result.created
        meta = result.idea["meta"]
        assert meta["hypothesis"] == CONTRACT["hypothesis"]
        assert meta["verify_method"].startswith("curl")
        assert meta["expected_evidence"].startswith("返回 200")
        assert meta["asset"] == "t/login"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 2. 确定性去重
# ---------------------------------------------------------------------------
async def test_synonym_is_deduplicated(tmp_path: Path) -> None:
    db, service = await _service(tmp_path)
    try:
        first = await service.upsert_contract(
            "ch1", "尝试对 /login 的 u 参数做字符串拼接注入", asset="t/login", **CONTRACT
        )
        assert first.created
        second = await service.upsert_contract(
            "ch1",
            "尝试对 /login 的 u 参数做 SQL 字符串拼接注入",
            asset="t/login",
            **CONTRACT,
        )
        assert not second.created
        assert second.dedupe_of == first.idea["id"]
        assert second.similarity >= 0.85
        count = await service.counts("ch1")
        assert sum(count.values()) == 1  # 没有多写一条
    finally:
        await db.close()


async def test_many_rephrasings_collapse_to_one(tmp_path: Path) -> None:
    """验收口径：同义不同措辞大量重复声明时，账本只留一条。"""
    db, service = await _service(tmp_path)
    try:
        phrasings = [
            "尝试对 /login 的 u 参数做字符串拼接注入",
            "尝试对 /login 的 u 参数做 SQL 字符串拼接注入",
            "尝试用 /login 的 u 参数做字符串拼接式注入",
            "对 /login 的 u 参数尝试字符串拼接注入",
        ]
        created = 0
        for text in phrasings:
            result = await service.upsert_contract("ch1", text, asset="t/login", **CONTRACT)
            created += 1 if result.created else 0
        assert created == 1
        total = sum((await service.counts("ch1")).values())
        assert total == 1
    finally:
        await db.close()


async def test_medium_similarity_forces_lineage(tmp_path: Path) -> None:
    """中等相似：允许新建，但必须带复核血缘（parent_ids 指向被复核方向）。"""
    db, service = await _service(tmp_path)
    try:
        first = await service.upsert_contract(
            "ch1", "尝试对 /login 的 u 参数做字符串拼接注入", asset="t/login", **CONTRACT
        )
        similar = "尝试对 /login 的 u 参数做布尔盲注"
        score = similarity(similar, first.idea["text"])
        assert 0 < score < 0.85  # 前提：这两句确实不同但相关
        second = await service.upsert_contract(
            "ch1",
            similar,
            asset="t/login",
            reject_threshold=0.95,  # 收紧拒绝阈值，强制走"复核"分支
            review_threshold=0.3,
            **CONTRACT,
        )
        assert second.created
        assert f"idea:{first.idea['id']}" in second.idea["meta"]["parent_ids"]
        assert second.dedupe_of == first.idea["id"]
    finally:
        await db.close()


async def test_unrelated_direction_is_not_deduplicated(tmp_path: Path) -> None:
    db, service = await _service(tmp_path)
    try:
        await service.upsert_contract("ch1", "识别首页使用的 Web 框架与版本", asset="t/", **CONTRACT)
        other = await service.upsert_contract(
            "ch1", "上传点是否存在任意文件写入", asset="t/upload", **CONTRACT
        )
        assert other.created
        assert not other.dedupe_of
    finally:
        await db.close()


async def test_different_asset_is_not_deduplicated(tmp_path: Path) -> None:
    """两个不同入口上的同一句话术，不算重复（否则会漏掉真正的新入口）。"""
    db, service = await _service(tmp_path)
    try:
        await service.upsert_contract("ch1", "尝试管理员弱口令登录", asset="t/admin", **CONTRACT)
        second = await service.upsert_contract(
            "ch1", "尝试管理员弱口令登录", asset="t/portal", **CONTRACT
        )
        assert second.created
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 3. 旧数据兼容
# ---------------------------------------------------------------------------
async def test_legacy_idea_without_contract_is_compatible(tmp_path: Path) -> None:
    db, service = await _service(tmp_path)
    repos = Repos(db)
    try:
        legacy = await repos.ideas.create(
            challenge_id="ch1", text="老版本写入的方向（没有契约字段）", created_by="agent"
        )
        assert legacy["status"] == IdeaStatus.PENDING.value
        assert not (legacy["meta"] or {}).get("hypothesis")
        # 新方向照常可写，且不会被旧数据卡住
        result = await service.upsert_contract("ch1", "全新的方向：检查 /api 未授权访问", **CONTRACT)
        assert result.created
        # 旧方向仍可正常走状态机
        transitioned = await service.transition(
            "ch1", legacy["id"], "testing", solver_run_id="solver_x"
        )
        assert transitioned.to_status is IdeaStatus.TESTING
    finally:
        await db.close()


async def test_attempt_counter_increments_on_retry(tmp_path: Path) -> None:
    """attempt 在"重派"时累加：这是重派预算的唯一依据。"""
    db, service = await _service(tmp_path)
    try:
        idea = (await service.upsert_contract("ch1", "尝试 /backup 目录遍历", **CONTRACT)).idea
        idea = (await service.transition("ch1", idea["id"], "testing", solver_run_id="s1")).idea
        assert idea["meta"]["attempt"] == 1
        idea = (
            await service.transition("ch1", idea["id"], "exhausted", evidence_summary="预算掐断")
        ).idea
        assert idea["meta"]["last_outcome"] == "exhausted"
        idea = (await service.transition("ch1", idea["id"], "testing", solver_run_id="s2")).idea
        assert idea["meta"]["attempt"] == 2
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 4. 开关与配置默认值
# ---------------------------------------------------------------------------
def test_config_defaults() -> None:
    config = AppConfig(db_path=":memory:", project_root=REPO_ROOT)
    assert config.state_v2.intent_contract is True
    assert config.state_v2.intent_contract_strict is True
    assert config.state_v2.dedupe_threshold == 0.85
    assert config.solver.terminal_states_v2 is True
    assert config.solver.settlement_v2 is True
    assert config.dispatcher.rules_v2 is True
