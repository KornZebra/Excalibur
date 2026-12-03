"""v11：吸收 ARTEX 三机制的回归测试（确定性控制面 / 持久 todo / 过程痕迹 / 资产覆盖度）。

所有测试均为本地纯逻辑或 SQLite 内存级操作，不访问网络、不调用 LLM。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from ctfagent.config import AppConfig
from ctfagent.orchestrator.policy import (
    ChallengeSnapshot,
    IdeaView,
    Policy,
    SpawnExplore,
    SpawnReason,
    TodoView,
    dependency_blockers,
)
from ctfagent.state.ideas import IdeaService, normalize_dependencies
from ctfagent.state.renderer import RenderInputs, render_worker_context
from ctfagent.storage.db import Database
from ctfagent.storage.repos import Repos


def test_dependency_normalization_and_pure_judgement() -> None:
    deps = normalize_dependencies(["a1", "todo:t1", "fact:端口80", "todo:t1", "  ", "fact:"])
    assert deps == ["idea:a1", "todo:t1", "fact:端口80"]

    snapshot = ChallengeSnapshot(
        challenge_id="ch1",
        ideas=[
            IdeaView(id="a1", text="前置", status="verified"),
            IdeaView(id="a2", text="死结", status="failed"),
        ],
        todos=[TodoView(id="t1", content="侦察", status="completed")],
        fact_texts=("目标开放 80 端口",),
    )
    ready = IdeaView(id="b1", text="全部满足", status="pending", depends_on=("idea:a1", "todo:t1", "fact:80"))
    blocked_idea = IdeaView(id="b2", text="前置失败", status="pending", depends_on=("idea:a2",))
    blocked_todo = IdeaView(id="b3", text="todo 未完成", status="pending", depends_on=("todo:t9",))
    blocked_fact = IdeaView(id="b4", text="事实未出现", status="pending", depends_on=("fact:ssh",))
    assert dependency_blockers(ready, snapshot) == []
    assert "死结" in dependency_blockers(blocked_idea, snapshot)[0]
    assert "不存在" in dependency_blockers(blocked_todo, snapshot)[0]
    assert "未出现" in dependency_blockers(blocked_fact, snapshot)[0]
    assert snapshot.ready_pending_ideas == []
    assert {i.id for i in snapshot.blocked_pending_ideas} <= {"b2", "b3", "b4"}


def test_policy_r1_only_allows_ready_ideas() -> None:
    cfg = AppConfig()
    policy = Policy(cfg)
    snapshot = ChallengeSnapshot(
        challenge_id="ch1",
        ideas=[
            IdeaView(id="blocked", text="等待前置", status="pending", created_at="2026-01-01", depends_on=("fact:nope",)),
            IdeaView(id="ready", text="可执行", status="pending", created_at="2026-01-02"),
        ],
        running_count=0,
        bootstraps_done=1,
        since_last_spawn_seconds=None,
    )
    action = policy.decide(snapshot)
    assert isinstance(action, SpawnExplore)
    assert action.idea_id == "ready"


def test_policy_r1b_triggers_reason_when_all_pending_blocked() -> None:
    cfg = AppConfig()
    policy = Policy(cfg)
    snapshot = ChallengeSnapshot(
        challenge_id="ch1",
        ideas=[IdeaView(id="blocked", text="等待前置", status="pending", depends_on=("fact:nope",))],
        running_count=0,
        bootstraps_done=1,
        since_last_spawn_seconds=None,
    )
    action = policy.decide(snapshot)
    assert isinstance(action, SpawnReason)
    assert "R1b" in action.reason


def test_idea_dependencies_asset_and_coverage_roundtrip(tmp_path: Path) -> None:
    async def _inner() -> None:
        db = Database(tmp_path / "v11.db")
        await db.connect()
        try:
            repos = Repos(db)
            service = IdeaService(repos)
            first, created = await service.upsert("ch1", "侦察 80 端口", asset="10.0.0.1:80")
            assert created and first["meta"]["asset"] == "10.0.0.1:80"
            second, created2 = await service.upsert(
                "ch1",
                "尝试弱口令",
                depends_on=["idea:" + first["id"], "fact:开放端口"],
                asset="10.0.0.1:80",
            )
            assert created2
            assert second["meta"]["depends_on"] == ["idea:" + first["id"], "fact:开放端口"]
            # 去重命中时也要合并元数据（不因重复声明丢依赖）
            again, created3 = await service.upsert("ch1", "尝试弱口令", depends_on=["todo:t1"])
            assert not created3
            assert again["meta"]["depends_on"] == ["todo:t1"]
            assert again["meta"]["asset"] == "10.0.0.1:80"

            coverage = await repos.asset_index.coverage("ch1")
            assert len(coverage) == 1
            assert coverage[0]["asset"] == "10.0.0.1:80"
            assert coverage[0]["ideas"] == 2
            assert coverage[0]["status"] == "unstaked"
        finally:
            await db.close()

    asyncio.run(_inner())


def test_trace_search_excludes_self_and_respects_challenge(tmp_path: Path) -> None:
    async def _inner() -> None:
        db = Database(tmp_path / "traces.db")
        await db.connect()
        try:
            repos = Repos(db)
            await repos.solver_traces.append(
                challenge_id="ch1",
                solver_run_id="run_a",
                kind="observation",
                summary="发现 /admin 返回 401",
                asset="10.0.0.1/admin",
            )
            await repos.solver_traces.append(
                challenge_id="ch1",
                solver_run_id="run_b",
                kind="deadend",
                summary="/backup 是 404",
            )
            await repos.solver_traces.append(
                challenge_id="other",
                solver_run_id="run_c",
                kind="observation",
                summary="其他题目的痕迹",
            )
            mine = await repos.solver_traces.search("ch1", exclude_solver_run_id="run_a")
            assert [t["summary"] for t in mine] == ["/backup 是 404"]
            by_asset = await repos.solver_traces.search("ch1", asset="/admin")
            assert by_asset[0]["solverRunId"] == "run_a"
        finally:
            await db.close()

    asyncio.run(_inner())


def test_persistent_todo_chain(tmp_path: Path) -> None:
    async def _inner() -> None:
        db = Database(tmp_path / "todos.db")
        await db.connect()
        try:
            repos = Repos(db)
            first = await repos.challenge_todos.upsert(
                challenge_id="ch1", content="确认入口", depends_on=["fact:端口"]
            )
            second = await repos.challenge_todos.upsert(
                challenge_id="ch1",
                content="验证注入",
                depends_on=["todo:" + first["id"]],
                asset="10.0.0.1/login",
            )
            assert second["position"] == first["position"] + 1
            assert await repos.challenge_todos.update_status(first["id"], "completed")
            todos = await repos.challenge_todos.list("ch1")
            assert [t["status"] for t in todos] == ["completed", "pending"]
            assert todos[1]["dependsOn"] == ["todo:" + first["id"]]
            # 非法状态回落为 pending，不抛错（稳健性）
            bad = await repos.challenge_todos.upsert(challenge_id="ch1", content="坏状态", status="wat")
            assert bad["status"] == "pending"
        finally:
            await db.close()

    asyncio.run(_inner())


def test_worker_context_renders_todos_and_coverage() -> None:
    block = render_worker_context(
        {"id": "ch1", "name": "测试", "target": "10.0.0.1"},
        {"id": "sr1", "taskType": "explore"},
        inputs=RenderInputs(
            todos=[{"id": "t1", "status": "completed", "content": "确认入口", "dependsOn": []}],
            asset_coverage=[
                {"asset": "10.0.0.1/login", "status": "scouted", "factMemories": 0, "traces": 2}
            ],
        ),
    )
    assert "持久 todo 链" in block
    assert "确认入口" in block
    assert "资产覆盖度" in block
    assert "10.0.0.1/login" in block


def test_default_mode_is_roles() -> None:
    # 默认入口是对话解题（v1 deep 编排）；v2 黑板能力保留但需显式选择。
    assert AppConfig().multi_agent.mode == "roles"
