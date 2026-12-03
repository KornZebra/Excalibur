"""P2-10：finding 即时唤醒（账本写回立刻触发一轮决策）。

验收：
1. 写回 fact / 转 verified 会唤醒控制回路，不必等 Solver 跑完；
2. 有节流窗口：一次 run 里连续写多条 fact 不会把 Dispatcher 打成忙循环；
3. failure / note 不触发（它们不改变"哪些方向可派发"）；
4. 唤醒钩子按 challenge 隔离，别的题目写账本不能唤醒本题目；
5. `_spawn` 确实把钩子注入了 Solver 的 services。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ctfagent.config import AppConfig
from ctfagent.orchestrator.dispatcher import Dispatcher
from ctfagent.orchestrator.policy import ChallengeSnapshot
from ctfagent.state.ideas import IdeaService
from ctfagent.tools.builtin import idea_tools
from ctfagent.tools.context import ToolContext
from ctfagent.storage.db import Database
from ctfagent.storage.repos import Repos

pytestmark = pytest.mark.asyncio

CHALLENGE = "chal_wake"


def _bare_dispatcher(*, window: float = 3.0, challenge: str = CHALLENGE) -> Dispatcher:
    dispatcher = object.__new__(Dispatcher)
    config = AppConfig()
    dispatcher.config = config.model_copy(
        update={
            "dispatcher": config.dispatcher.model_copy(
                update={"ledger_wake_min_seconds": window}
            )
        }
    )
    dispatcher._wake = asyncio.Event()
    dispatcher._challenge_id = challenge
    dispatcher.ledger_wakes = 0
    dispatcher._ledger_wake_at = 0.0
    return dispatcher


# ----------------------------------------------------------------------
# 1. 唤醒与节流
# ----------------------------------------------------------------------
async def test_ledger_write_wakes_dispatcher() -> None:
    dispatcher = _bare_dispatcher(window=0.001)
    dispatcher.wake_ledger(CHALLENGE, "memory:fact")
    assert dispatcher._wake.is_set()
    assert dispatcher.ledger_wakes == 1


async def test_wake_is_throttled_inside_window() -> None:
    """一次 run 里连续写 5 条 fact：只唤醒一次（否则每轮 snapshot 都是 5~6 次查询）。"""
    dispatcher = _bare_dispatcher(window=30.0)
    for _ in range(5):
        dispatcher.wake_ledger(CHALLENGE, "memory:fact")
    assert dispatcher.ledger_wakes == 1


async def test_wake_resumes_after_window() -> None:
    dispatcher = _bare_dispatcher(window=0.01)
    dispatcher.wake_ledger(CHALLENGE, "memory:fact")
    await asyncio.sleep(0.02)
    dispatcher.wake_ledger(CHALLENGE, "memory:fact")
    assert dispatcher.ledger_wakes == 2


async def test_wake_disabled_by_zero_window() -> None:
    dispatcher = _bare_dispatcher(window=0.0)
    dispatcher.wake_ledger(CHALLENGE, "memory:fact")
    assert dispatcher.ledger_wakes == 0
    assert not dispatcher._wake.is_set()


async def test_wake_ignores_other_challenge() -> None:
    dispatcher = _bare_dispatcher(window=0.001)
    dispatcher.wake_ledger("another_challenge", "memory:fact")
    assert dispatcher.ledger_wakes == 0


# ----------------------------------------------------------------------
# 2. 工具层：只有"新结论"才唤醒
# ----------------------------------------------------------------------
async def _env(tmp_path: Path, hook_calls: list[str]):
    config = AppConfig(db_path=str(tmp_path / "wake.db"))
    database = Database(config.database_path)
    await database.connect()
    repos = Repos(database)
    challenge = await repos.challenges.upsert({"name": "唤醒测试题", "target": "http://t/"})
    challenge_id = str(challenge["id"])

    def _hook(reason: str) -> None:
        hook_calls.append(reason)

    ctx = ToolContext(
        config=config,
        repos=repos,
        registry=None,  # type: ignore[arg-type]
        execution_service=None,  # type: ignore[arg-type]
        conversation_id="conv_wake",
        run_id="run_wake",
        agent_id="ctf-agent",
        challenge_id=challenge_id,
        services={"ledger_wake": _hook},
    )
    return database, repos, ctx, challenge_id


async def test_fact_write_triggers_hook(tmp_path: Path) -> None:
    calls: list[str] = []
    database, _repos_obj, ctx, _cid = await _env(tmp_path, calls)
    try:
        outcome = await idea_tools.memory_write(
            {"kind": "fact", "summary": "/login 存在注入点", "confidence": "inferred"}, ctx
        )
        assert not outcome.is_error
        assert calls == ["memory:fact"]
    finally:
        await database.close()


async def test_failure_and_note_do_not_trigger(tmp_path: Path) -> None:
    """failure/note 不改变"哪些方向可派发"，唤醒了也只是白跑一轮。"""
    calls: list[str] = []
    database, _repos_obj, ctx, _cid = await _env(tmp_path, calls)
    try:
        await idea_tools.memory_write({"kind": "failure", "summary": "/backup 404"}, ctx)
        await idea_tools.memory_write({"kind": "note", "summary": "响应头有 nginx"}, ctx)
        assert calls == []
    finally:
        await database.close()


async def test_verified_transition_triggers_hook(tmp_path: Path) -> None:
    calls: list[str] = []
    database, repos, ctx, challenge_id = await _env(tmp_path, calls)
    try:
        idea, _ = await IdeaService(repos).upsert(challenge_id, "在 /login 试注入拿 flag")
        # 先给一条 observed 事实，绕过"只有推断不能 verified"的闸门
        await idea_tools.memory_write(
            {
                "kind": "fact",
                "summary": "/login 的 u 参数拼接注入成功",
                "confidence": "observed",
                "evidence": "curl ... → 500 SQL 报错",
            },
            ctx,
        )
        calls.clear()
        await idea_tools.idea_transition({"idea_id": str(idea["id"]), "status": "testing"}, ctx)
        outcome = await idea_tools.idea_transition(
            {
                "idea_id": str(idea["id"]),
                "status": "verified",
                "evidence_summary": "u=%27 触发 SQL 报错，随后 union 读出 flag",
            },
            ctx,
        )
        assert not outcome.is_error
        assert calls == ["idea:verified"]
    finally:
        await database.close()


async def test_missing_hook_is_silent(tmp_path: Path) -> None:
    """roles 模式/单轮问答没有注入钩子，写入必须照常成功。"""
    calls: list[str] = []
    database, _repos_obj, ctx, _cid = await _env(tmp_path, calls)
    try:
        ctx.services.pop("ledger_wake")
        outcome = await idea_tools.memory_write({"kind": "fact", "summary": "随便一条"}, ctx)
        assert not outcome.is_error
        assert calls == []
    finally:
        await database.close()


# ----------------------------------------------------------------------
# 3. 装配：`_spawn` 必须把钩子带进 Solver 的 services
# ----------------------------------------------------------------------
class _FakePool:
    def __init__(self) -> None:
        self.specs: list[Any] = []
        self._tasks: dict[str, Any] = {}

    def has_capacity(self) -> bool:
        return True

    def start(self, spec: Any) -> None:
        self.specs.append(spec)


async def _empty_get(_challenge_id: str) -> None:
    return None


async def test_spawn_injects_ledger_wake_service() -> None:
    dispatcher = _bare_dispatcher(window=3.0)
    dispatcher.repos = SimpleNamespace(challenges=SimpleNamespace(get=_empty_get))
    dispatcher.pool = _FakePool()
    dispatcher._worker_setup = lambda challenge: ("prompt", ["read_file"], "worker")  # type: ignore[assignment]
    dispatcher._last_spawn_at = None

    await dispatcher._spawn(
        ChallengeSnapshot(challenge_id=CHALLENGE),
        task_type="explore",
        idea={"id": "idea_1", "text": "在 /login 试注入"},
    )

    spec = dispatcher.pool.specs[0]
    assert spec.services and "ledger_wake" in spec.services
    # 钩子必须绑定到本 challenge（跨题隔离）
    calls_before = dispatcher.ledger_wakes
    spec.services["ledger_wake"]("memory:fact")
    assert dispatcher.ledger_wakes == calls_before + 1


async def test_ledger_wake_throttle_is_wall_clock_based() -> None:
    dispatcher = _bare_dispatcher(window=60.0)
    dispatcher._ledger_wake_at = time.monotonic() - 90
    dispatcher.wake_ledger(CHALLENGE, "memory:fact")
    assert dispatcher.ledger_wakes == 1
