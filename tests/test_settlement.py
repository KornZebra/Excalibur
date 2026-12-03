"""v12 预算与结算（P0-2）测试。

三层覆盖：
1. ``AgentBudget.phase()`` 纯函数穷举表；
2. 循环侧的阶段切换：换工具集、注入结算指令、撞限后 ``status=exhausted``；
3. 关闭开关时完全退回 v1（``status=max_iterations``，不注入结算）。
"""

from __future__ import annotations

import asyncio

import pytest

from ctfagent.agent.budget import AgentBudget
from ctfagent.models.types import ModelResponse
from ctfagent.orchestrator.solver_pool import build_conclude_instruction, conclude_kind

from .conftest import FakeModel, build_runtime, text_step, tool_call_step

SETTLE_MARK = "【结算阶段】"


# ---------------------------------------------------------------------------
# 1. 纯函数：阶段穷举
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("kwargs", "elapsed", "iterations", "expected"),
    [
        # 步数未用尽、无墙钟 → explore
        ({"explore_iterations": 10, "settle_iterations": 5}, 0, 1, "explore"),
        ({"explore_iterations": 10, "settle_iterations": 5}, 0, 10, "explore"),
        # 越过主线步数 → settle
        ({"explore_iterations": 10, "settle_iterations": 5}, 0, 11, "settle"),
        ({"explore_iterations": 10, "settle_iterations": 5}, 0, 15, "settle"),
        # 越过主线+结算 → hard_stop
        ({"explore_iterations": 10, "settle_iterations": 5}, 0, 16, "hard_stop"),
        # 软墙钟命中 → settle（即使步数还很宽裕）
        ({"explore_iterations": 100, "settle_iterations": 5, "explore_seconds": 60}, 60, 3, "settle"),
        ({"explore_iterations": 100, "settle_iterations": 5, "explore_seconds": 60}, 59.9, 3, "explore"),
        # 硬墙钟优先于一切
        (
            {"explore_iterations": 100, "settle_iterations": 5, "hard_seconds": 120},
            120,
            1,
            "hard_stop",
        ),
        # 未启用结算（settle_iterations=0）→ 永远 explore（v1 语义，由循环上限兜住）
        ({"explore_iterations": 3, "settle_iterations": 0}, 0, 999, "explore"),
        # 任务剩余夹逼：任务只剩 30s 时，即使自身软超时 600s 也按 30s 结算
        (
            {
                "explore_iterations": 100,
                "settle_iterations": 5,
                "explore_seconds": 600,
                "task_remaining_seconds": 30,
            },
            30,
            1,
            "settle",
        ),
    ],
)
def test_phase_table(kwargs: dict, elapsed: float, iterations: int, expected: str) -> None:
    budget = AgentBudget(**kwargs)
    assert budget.phase(elapsed, iterations) == expected


def test_effective_explore_seconds_is_min_of_self_and_task() -> None:
    assert AgentBudget(explore_iterations=1, explore_seconds=600).effective_explore_seconds() == 600
    assert (
        AgentBudget(
            explore_iterations=1, explore_seconds=600, task_remaining_seconds=30
        ).effective_explore_seconds()
        == 30
    )
    # 两者都没有 → 不启用墙钟
    assert AgentBudget(explore_iterations=1).effective_explore_seconds() == 0


def test_total_iterations() -> None:
    assert AgentBudget(explore_iterations=10, settle_iterations=8).total_iterations == 18
    assert AgentBudget(explore_iterations=10).total_iterations == 10


# ---------------------------------------------------------------------------
# 2. 循环集成：参与结算
# ---------------------------------------------------------------------------
def _settle_tools_requested(model: FakeModel, index: int) -> str:
    """把某次模型请求拍平成字符串，便于断言注入内容。"""
    return "\n".join(str(m.get("content") or "") for m in model.requests[index])


async def test_budget_cut_enters_settlement_and_marks_exhausted(tmp_path) -> None:
    model = FakeModel()
    runtime = await build_runtime(tmp_path, model)
    try:
        # 主线 2 步 + 结算 2 步 = 4 步上限；模型每步都调工具，不会自然收尾
        for i in range(4):
            model.push(tool_call_step(call_id=f"c{i}", name="noop"))
        runner = runtime.runner_factory()
        result = await runner.run(
            "测试预算结算",
            agent_id="ctf-agent",
            tool_names=["noop"],
            max_iterations=2,
            is_sub_agent=True,
            settlement_turns=2,
            settlement_tool_names=["noop"],
        )
        assert result.status == "exhausted"  # 不是 max_iterations（失败语义）
        assert result.iterations == 4
        # 第 3 次请求（第一次进入结算）必须带上结算指令
        assert SETTLE_MARK in _settle_tools_requested(model, 2)
        # 前两次（主线）不应出现结算指令
        assert SETTLE_MARK not in _settle_tools_requested(model, 0)
        assert SETTLE_MARK not in _settle_tools_requested(model, 1)
    finally:
        await runtime.close()


async def test_settlement_narrows_toolset(tmp_path) -> None:
    """结算阶段的工具集收缩：不在白名单里的工具直接被拒（不执行）。"""
    model = FakeModel()
    runtime = await build_runtime(tmp_path, model)
    try:
        model.push(tool_call_step(call_id="c1", name="noop"))
        model.push(tool_call_step(call_id="c2", name="slow_tool"))  # 结算期调用非白名单工具
        model.push(text_step("已把结论写回账本"))
        runner = runtime.runner_factory()
        result = await runner.run(
            "测试工具收缩",
            agent_id="ctf-agent",
            tool_names=["noop", "slow_tool"],
            max_iterations=1,
            is_sub_agent=True,
            settlement_turns=2,
            settlement_tool_names=["noop"],
        )
        assert result.iterations == 3
        # slow_tool 在结算期不在允许集 → 回填"不在可用列表"（而不是真的执行挂起）
        tool_msgs = [m for req in model.requests for m in req if m.get("role") == "tool"]
        assert any("不在当前代理的可用列表中" in str(m.get("content") or "") for m in tool_msgs)
    finally:
        await runtime.close()


async def test_soft_wall_clock_triggers_settlement(tmp_path) -> None:
    """软墙钟命中同样进结算（不必等步数耗尽）。"""
    model = FakeModel()
    runtime = await build_runtime(tmp_path, model)
    try:
        async def _slow_step(_model: FakeModel) -> ModelResponse:
            await asyncio.sleep(0.05)
            return tool_call_step(call_id="c1", name="noop")

        model.push(_slow_step)
        model.push(tool_call_step(call_id="c2", name="noop"))
        model.push(text_step("结算完成"))
        runner = runtime.runner_factory()
        result = await runner.run(
            "测试软墙钟结算",
            agent_id="ctf-agent",
            tool_names=["noop"],
            max_iterations=10,  # 步数远未用尽
            is_sub_agent=True,
            settlement_turns=3,
            settlement_tool_names=["noop"],
            settle_after_seconds=0.001,
        )
        assert SETTLE_MARK in _settle_tools_requested(model, 1)
        assert result.status == "completed"
    finally:
        await runtime.close()


async def test_settlement_disabled_keeps_v1_status(tmp_path) -> None:
    model = FakeModel()
    runtime = await build_runtime(tmp_path, model)
    try:
        for i in range(2):
            model.push(tool_call_step(call_id=f"c{i}", name="noop"))
        runner = runtime.runner_factory()
        result = await runner.run(
            "测试关闭结算",
            agent_id="ctf-agent",
            tool_names=["noop"],
            max_iterations=2,
            is_sub_agent=True,
        )
        assert result.status == "max_iterations"
        assert SETTLE_MARK not in _settle_tools_requested(model, 0)
    finally:
        await runtime.close()


async def test_settlement_notice_forbids_new_probing(tmp_path) -> None:
    """结算指令必须明确要求"停止探测、逐条写回"，否则模型会继续跑命令。"""
    model = FakeModel()
    runtime = await build_runtime(tmp_path, model)
    try:
        model.push(tool_call_step(call_id="c1", name="noop"))
        model.push(text_step("写回完成"))
        runner = runtime.runner_factory()
        await runner.run(
            "测试结算指令",
            agent_id="ctf-agent",
            tool_names=["noop"],
            max_iterations=1,
            is_sub_agent=True,
            settlement_turns=2,
            settlement_tool_names=["noop"],
        )
        notice = _settle_tools_requested(model, 1)
        assert SETTLE_MARK in notice
        assert "memory_write" in notice and "idea_transition" in notice
        assert "exhausted" in notice  # 明确告诉模型"预算掐断"该用哪个状态
    finally:
        await runtime.close()


# ---------------------------------------------------------------------------
# 3. 收尾词按原因分流（P0-5）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("outcome", "task_level", "expected"),
    [
        ("cancelled", False, "stopped"),
        ("human_stop", False, "stopped"),
        ("soft_timeout_no_progress", False, "soft"),
        ("runner_max_iterations", False, "steps"),
        ("runner_exhausted", False, "steps"),
        ("done", False, "steps"),
        # 任务级到点优先于单次原因（措辞必须区分"整场结束"）
        ("runner_exhausted", True, "task"),
        ("cancelled", True, "stopped"),  # 人工停止仍有最高优先级
    ],
)
def test_conclude_kind(outcome: str, task_level: bool, expected: str) -> None:
    assert conclude_kind(outcome, task_level=task_level) == expected


def test_task_level_wording_differs_from_per_run() -> None:
    """任务到点必须明确"整场结束"，不能和"本轮结束"用同一句。"""
    per_run = build_conclude_instruction("runner_exhausted")
    task = build_conclude_instruction("runner_exhausted", task_level=True)
    assert per_run != task
    assert "整场探索的结束" in task
    assert "整场探索的结束" not in per_run


def test_stopped_instruction_forbids_probing() -> None:
    text = build_conclude_instruction("cancelled")
    assert "人工停止" in text
    assert "不要再执行任何命令" in text


def test_every_instruction_offers_exhausted_escape() -> None:
    """所有收尾词都必须给出 exhausted 这个出口，否则模型只会写 failed。"""
    for kind in ("runner_exhausted", "soft_timeout_no_progress", "done"):
        assert "exhausted" in build_conclude_instruction(kind)
