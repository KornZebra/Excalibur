"""P2-11：目标量化验收（拿够目标 flag 才算成功）。

验收：
1. 目标数解析：meta 优先、描述文本兜底、误匹配有大数保护、缺省 1；
2. 进度语义：重复提交同一 flag 只算一个；部分达成不算成功；
3. 控制回路集成：required=2 时 1 个 flag 不判 SUCCESS，2 个才判；
4. 关闭开关后退回"任意一个即成功"（单 flag 题行为完全不变）；
5. 交接包把"还差几个"写给 Worker。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ctfagent.config import AppConfig
from ctfagent.orchestrator.dispatcher import Dispatcher
from ctfagent.orchestrator.goal import (
    MAX_REQUIRED_FLAGS,
    GoalProgress,
    goal_progress,
    parse_required_flags,
    validated_flag_values,
)
from ctfagent.orchestrator.policy import ChallengeSnapshot
from ctfagent.storage.db import Database
from ctfagent.storage.repos import Repos

pytestmark = pytest.mark.asyncio


class _FakePool:
    def __init__(self) -> None:
        self._tasks: dict[str, Any] = {}
        self.specs: list[Any] = []

    def active(self) -> list[Any]:
        return []

    def has_capacity(self) -> bool:
        return True

    def stats(self) -> dict[str, int]:
        return {"active": 0}

    def start(self, spec: Any) -> None:
        self.specs.append(spec)

    def attach_wake(self, event: Any) -> None:
        return None


# ----------------------------------------------------------------------
# 1. 解析
# ----------------------------------------------------------------------
async def test_meta_required_flags_wins() -> None:
    assert parse_required_flags({"meta": {"requiredFlags": 3}, "description": "共 2 个 flag"}) == 3


async def test_parse_from_description_variants() -> None:
    assert parse_required_flags({"description": "本题共 2 个 flag，分属两台机器"}) == 2
    assert parse_required_flags({"description": "collect 3 flags to win"}) == 3
    assert parse_required_flags({"description": "flag ×4 分布在不同容器"}) == 4
    assert parse_required_flags({"name": "共 5 个 flag 的综合题"}) == 5


async def test_default_is_one_and_out_of_range_is_ignored() -> None:
    assert parse_required_flags(None) == 1
    assert parse_required_flags({"description": "拿到 flag 即可"}) == 1
    # 误匹配保护：行号之类的数字不能被当成目标数
    assert parse_required_flags({"description": "共 1 个 flag，出现在第 999 行"}) == 1
    assert parse_required_flags({"meta": {"requiredFlags": 9999}}) == 1
    assert MAX_REQUIRED_FLAGS == 32


# ----------------------------------------------------------------------
# 2. 进度语义
# ----------------------------------------------------------------------
async def test_progress_counts_unique_validated_values() -> None:
    flags = [
        {"value": "flag{a}", "validated": True},
        {"value": "flag{a}", "validated": True},  # 重复提交同一个
        {"value": "flag{b}", "validated": False},  # 未通过校验
    ]
    assert validated_flag_values(flags) == ["flag{a}"]
    progress = goal_progress(flags, 2)
    assert (progress.have, progress.required, progress.satisfied) == (1, 2, False)
    assert progress.partial is True
    assert "1/2" in progress.brief()


async def test_single_flag_goal_is_unchanged() -> None:
    progress = goal_progress([{"value": "flag{a}", "validated": True}], 1)
    assert progress.satisfied is True
    assert GoalProgress(have=1, required=1).remaining == 0


# ----------------------------------------------------------------------
# 3. 控制回路集成
# ----------------------------------------------------------------------
async def _dispatcher(tmp_path: Path, *, quantified: bool, meta: dict[str, Any]):
    config = AppConfig(db_path=str(tmp_path / f"goal-{quantified}.db"))
    config = config.model_copy(
        update={
            "termination": config.termination.model_copy(
                update={"quantified_goal": quantified}
            )
        }
    )
    database = Database(config.database_path)
    await database.connect()
    repos = Repos(database)
    challenge = await repos.challenges.upsert(
        {"name": "多 flag 测试题", "target": "http://t/", "meta": meta}
    )
    dispatcher = Dispatcher(
        config=config,
        repos=repos,
        pool=_FakePool(),  # type: ignore[arg-type]
        interval_seconds=0.05,
    )
    return database, repos, dispatcher, str(challenge["id"])


async def test_partial_flags_do_not_end_challenge(tmp_path: Path) -> None:
    database, repos, dispatcher, challenge_id = await _dispatcher(
        tmp_path, quantified=True, meta={"requiredFlags": 2}
    )
    try:
        await repos.flags.add(value="flag{one}", challenge_id=challenge_id, validated=True)
        snapshot = await dispatcher.snapshot(challenge_id)
        assert snapshot.goal_have == 1 and snapshot.goal_required == 2
        assert snapshot.flag_verified is False, "只拿到一半不能宣布成功"

        await repos.flags.add(value="flag{two}", challenge_id=challenge_id, validated=True)
        snapshot = await dispatcher.snapshot(challenge_id)
        assert snapshot.goal_have == 2
        assert snapshot.flag_verified is True
    finally:
        await database.close()


async def test_switch_off_restores_any_flag_success(tmp_path: Path) -> None:
    database, repos, dispatcher, challenge_id = await _dispatcher(
        tmp_path, quantified=False, meta={"requiredFlags": 3}
    )
    try:
        await repos.flags.add(value="flag{one}", challenge_id=challenge_id, validated=True)
        snapshot = await dispatcher.snapshot(challenge_id)
        assert snapshot.flag_verified is True, "关闭量化验收后退回 v13 行为"
        assert snapshot.goal_required == 1
    finally:
        await database.close()


async def test_required_flags_parsed_from_description(tmp_path: Path) -> None:
    database, repos, dispatcher, challenge_id = await _dispatcher(
        tmp_path, quantified=True, meta={}
    )
    try:
        await repos.challenges.upsert(
            {
                "id": challenge_id,
                "name": "两阶段题",
                "target": "http://t/",
                "description": "本题共 2 个 flag，请全部提交",
            }
        )
        snapshot = await dispatcher.snapshot(challenge_id)
        assert snapshot.goal_required == 2
    finally:
        await database.close()


# ----------------------------------------------------------------------
# 4. 交接包
# ----------------------------------------------------------------------
async def test_handoff_tells_worker_remaining_flags(tmp_path: Path) -> None:
    database, _repos_obj, dispatcher, challenge_id = await _dispatcher(
        tmp_path, quantified=True, meta={"requiredFlags": 3}
    )
    try:
        dispatcher._worker_setup = lambda challenge: ("prompt", ["read_file"], "worker")  # type: ignore[assignment]
        await dispatcher._spawn(
            ChallengeSnapshot(challenge_id=challenge_id, goal_have=1, goal_required=3),
            task_type="explore",
            idea={"id": "idea_1", "text": "先在 web01 拿第一个 flag"},
        )
        spec = dispatcher.pool.specs[0]  # type: ignore[attr-defined]
        assert "需要 3 个 flag" in spec.handoff
        assert "已取得 1 个" in spec.handoff
    finally:
        await database.close()
