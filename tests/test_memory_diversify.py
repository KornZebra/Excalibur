"""P2-13：账本取样按"来源方向"轮转（折叠的实用版）。

验收：
1. 同一方向的琐碎结论不会挤掉其他方向——N 条预算覆盖尽量多的方向；
2. 无来源的全局结论（bootstrap 阶段）优先保留；
3. 同一方向内部仍按时间倒序；
4. 关闭开关后退回"最近 N 条"的原行为。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ctfagent.config import AppConfig
from ctfagent.state.memory import MemoryService, diversify_by_source
from ctfagent.storage.db import Database
from ctfagent.storage.repos import Repos

pytestmark = pytest.mark.asyncio


def _m(mid: str, source: str = "", kind: str = "fact") -> dict:
    return {
        "id": mid,
        "kind": kind,
        "summary": f"结论 {mid}",
        "fromIdeaId": source,
        "confidence": "observed",
    }


# ----------------------------------------------------------------------
# 1. 轮转语义（纯函数）
# ----------------------------------------------------------------------
async def test_single_direction_does_not_starve_others() -> None:
    memories = [_m(f"a{i}", "idea_A") for i in range(6)] + [_m("b0", "idea_B")]
    picked = diversify_by_source(memories, 3)
    sources = [m["fromIdeaId"] for m in picked]
    assert len(picked) == 3
    assert "idea_A" in sources and "idea_B" in sources, "另一方向被挤掉了"


async def test_round_robin_across_three_directions() -> None:
    memories = (
        [_m(f"a{i}", "idea_A") for i in range(3)]
        + [_m(f"b{i}", "idea_B") for i in range(3)]
        + [_m(f"c{i}", "idea_C") for i in range(3)]
    )
    picked = diversify_by_source(memories, 3)
    assert sorted({m["fromIdeaId"] for m in picked}) == ["idea_A", "idea_B", "idea_C"]


async def test_global_entries_are_kept_first() -> None:
    memories = [_m("g0"), _m("g1"), _m("a0", "idea_A"), _m("a1", "idea_A")]
    picked = diversify_by_source(memories, 2)
    assert [m["id"] for m in picked] == ["g0", "g1"]


async def test_within_direction_keeps_input_order() -> None:
    memories = [_m("a0", "idea_A"), _m("a1", "idea_A"), _m("a2", "idea_A")]
    picked = diversify_by_source(memories, 3)
    assert [m["id"] for m in picked] == ["a0", "a1", "a2"]


async def test_edge_cases() -> None:
    assert diversify_by_source([], 5) == []
    assert diversify_by_source([_m("a0")], 0) == []
    # 候选少于预算：全部返回，不重复
    picked = diversify_by_source([_m("a0", "idea_A"), _m("b0", "idea_B")], 10)
    assert sorted(m["id"] for m in picked) == ["a0", "b0"]


# ----------------------------------------------------------------------
# 2. MemoryService.recent 集成
# ----------------------------------------------------------------------
async def _service(tmp_path: Path):
    config = AppConfig(db_path=str(tmp_path / "diversify.db"))
    database = Database(config.database_path)
    await database.connect()
    repos = Repos(database)
    challenge = await repos.challenges.upsert({"name": "轮转测试题", "target": "http://t/"})
    return database, repos, str(challenge["id"])


async def test_recent_diversifies_by_default(tmp_path: Path) -> None:
    database, repos, challenge_id = await _service(tmp_path)
    try:
        service = MemoryService(repos)
        for i in range(6):
            memory = await service.write(
                challenge_id, "fact", f"/login 的细节 {i}", evidence=f"curl {i}"
            )
            # 模拟"同一方向产出的多条事实"
            await repos.db.execute(
                "UPDATE memories SET from_idea_id=? WHERE id=?", ("idea_A", memory["id"])
            )
        other = await service.write(challenge_id, "fact", "/admin 存在越权", evidence="curl /admin")
        await repos.db.execute(
            "UPDATE memories SET from_idea_id=? WHERE id=?", ("idea_B", other["id"])
        )

        picked = await service.recent(challenge_id, limit=3)
        assert len(picked) == 3
        assert {m.get("fromIdeaId") for m in picked} == {"idea_A", "idea_B"}
        # 同一方向被选中 2 条，另一方向 1 条（预算 3 条覆盖了 2 个方向）
        a_items = [m for m in picked if m.get("fromIdeaId") == "idea_A"]
        b_items = [m for m in picked if m.get("fromIdeaId") == "idea_B"]
        assert len(a_items) == 2 and len(b_items) == 1
    finally:
        await database.close()


async def test_recent_switch_off_restores_recency(tmp_path: Path) -> None:
    database, repos, challenge_id = await _service(tmp_path)
    try:
        service = MemoryService(repos)
        for i in range(6):
            memory = await service.write(challenge_id, "fact", f"/login 细节 {i}")
            await repos.db.execute(
                "UPDATE memories SET from_idea_id=? WHERE id=?", ("idea_A", memory["id"])
            )
        other = await service.write(challenge_id, "fact", "/admin 越权")
        await repos.db.execute(
            "UPDATE memories SET from_idea_id=? WHERE id=?", ("idea_B", other["id"])
        )

        picked = await service.recent(challenge_id, limit=3, diversify=False)
        # 关闭轮转 = 纯时间序（最新写入排第一，rowid DESC 兜底同毫秒）
        assert [m["summary"] for m in picked][0] == "/admin 越权"
        assert len(picked) == 3
    finally:
        await database.close()
