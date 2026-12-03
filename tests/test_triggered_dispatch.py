"""P1-6：触发式调度 + debounce。

验收（对应方案 §3.4）：
1. 事件到达后 <1s 就决策一次，不必等满 ``interval``；
2. 无事件时按 ``interval`` 醒来做心跳（R7 必产地板依赖它）；
3. 突发多个事件只产生**一次**决策（debounce 合并）。
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from ctfagent.orchestrator.dispatcher import Dispatcher
from ctfagent.orchestrator.solver_pool import SolverPool

pytestmark = pytest.mark.asyncio

#: 判定"立即"的宽松上界（真实值 ~0.05s，卡在 1s 以保证 CI 稳定）
IMMEDIATE = 1.0


def _bare_dispatcher(*, interval: float, debounce: float) -> Dispatcher:
    """只装配 ``_idle`` 需要的字段（避开 __init__ 的 DB/pool 依赖）。"""
    dispatcher = object.__new__(Dispatcher)
    dispatcher._wake = asyncio.Event()
    dispatcher.interval_seconds = interval
    dispatcher.debounce_seconds = debounce
    dispatcher.wake_events = 0
    dispatcher.wake_timeouts = 0
    return dispatcher


class _FakeRun:
    solver_run_id = "solver_test"


def _bare_pool() -> SolverPool:
    pool = object.__new__(SolverPool)
    pool._tasks = {}
    pool._runs = {}
    pool._results = {}
    pool.wake_event = None
    return pool


# ----------------------------------------------------------------------
# 1. 事件唤醒
# ----------------------------------------------------------------------
async def test_event_wakes_immediately() -> None:
    """Solver 结束 → 事件 → 立即返回（不等几乎无限的 interval）。"""
    dispatcher = _bare_dispatcher(interval=5.0, debounce=0.0)
    started = time.monotonic()
    asyncio.get_running_loop().call_later(0.05, dispatcher._wake.set)
    await dispatcher._idle()
    elapsed = time.monotonic() - started

    assert elapsed < IMMEDIATE
    assert dispatcher.wake_events == 1
    assert dispatcher.wake_timeouts == 0


# ----------------------------------------------------------------------
# 2. 无事件按 interval 心跳
# ----------------------------------------------------------------------
async def test_timeout_fallback_keeps_heartbeat() -> None:
    dispatcher = _bare_dispatcher(interval=0.05, debounce=0.0)
    await dispatcher._idle()
    assert dispatcher.wake_timeouts == 1
    assert dispatcher.wake_events == 0


# ----------------------------------------------------------------------
# 3. debounce 合并突发
# ----------------------------------------------------------------------
async def test_debounce_merges_burst_into_one_decision() -> None:
    """4 个 Solver 同时结束（4 次 set）只应引发 1 次决策。"""
    dispatcher = _bare_dispatcher(interval=5.0, debounce=0.15)

    async def burst() -> None:
        for _ in range(4):
            await asyncio.sleep(0.02)
            dispatcher._wake.set()

    producer = asyncio.create_task(burst())
    await dispatcher._idle()
    await producer

    assert dispatcher.wake_events == 1
    # 合并窗内的事件已被这一轮 snapshot 覆盖，必须清空，否则下一轮会多醒一次
    assert not dispatcher._wake.is_set()

    # 反向验证：紧接着再空闲一次，只能是因为超时（若事件没清就会立刻醒）
    dispatcher.interval_seconds = 0.05
    await dispatcher._idle()
    assert dispatcher.wake_timeouts == 1


async def test_event_arriving_during_decision_is_not_lost() -> None:
    """决策期间（还没进 _idle）到达的事件必须保住，不能因为清标志而丢掉。"""
    dispatcher = _bare_dispatcher(interval=5.0, debounce=0.0)
    dispatcher._wake.set()  # 模拟"派发过程中 Solver 已经结束"
    await dispatcher._idle()
    assert dispatcher.wake_events == 1


# ----------------------------------------------------------------------
# 4. SolverPool → Dispatcher 的接线
# ----------------------------------------------------------------------
async def test_pool_wakes_dispatcher_when_solver_finishes() -> None:
    pool = _bare_pool()
    event = asyncio.Event()
    pool.attach_wake(event)

    async def _noop() -> SimpleNamespace:
        return SimpleNamespace(solver_run_id="solver_test")

    task = asyncio.create_task(_noop())
    await task
    pool._tasks["slot1"] = task
    pool._collect("slot1", _FakeRun(), task)  # type: ignore[arg-type]
    assert event.is_set()
    assert "slot1" not in pool._tasks


async def test_pool_without_wake_event_is_noop() -> None:
    """未接线时 _collect 依然工作（不抛异常），保证 v1/无 Dispatcher 场景不受影响。"""
    pool = _bare_pool()

    async def _noop() -> SimpleNamespace:
        return SimpleNamespace(solver_run_id="solver_test")

    task = asyncio.create_task(_noop())
    await task
    pool._collect("slot1", _FakeRun(), task)  # type: ignore[arg-type]
    assert pool._tasks == {}
