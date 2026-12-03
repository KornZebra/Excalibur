"""P1-9：工具结果 30KB + 只读并发。

验收（对应方案 §3.7）：
1. ``max_tool_result_bytes`` 默认 30KB（不再动不动落盘，减少"截断→重跑"）；
2. 同一轮连续**只读**工具并发执行，墙钟接近单次而不是 N 次之和；
3. 结果按发起顺序回填（tool_call_id 一一对应），模型侧语义与串行一致；
4. 关闭开关或非白名单工具 → 退回串行。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from ctfagent.agent import loop as loop_module
from ctfagent.config import AppConfig
from ctfagent.models.types import ModelResponse, ToolCall, ToolOutcome
from ctfagent.tools.guard import DEFAULT_MAX_RESULT_BYTES, guard_output
from ctfagent.tools.registry import ToolDefinition

from .conftest import FakeModel, build_runtime, text_step

pytestmark = pytest.mark.asyncio

#: 单个只读工具的耗时（秒）——阈值按它推导，避免绝对时长断言太脆
SLOW = 0.3


def _two_reads() -> ModelResponse:
    return ModelResponse(
        content="",
        tool_calls=[
            ToolCall(id="c1", name="slow_read", arguments={"n": 1}),
            ToolCall(id="c2", name="slow_read", arguments={"n": 2}),
        ],
        finish_reason="tool_calls",
    )


async def _runtime_with_slow_read(tmp_path: Path, model: FakeModel, *, parallel: bool):
    runtime = await build_runtime(tmp_path, model)
    config = runtime.config
    runtime.config = config.model_copy(
        update={
            "agent": config.agent.model_copy(
                update={"parallel_readonly_tools": parallel, "max_concurrent_tools": 8}
            )
        }
    )

    async def _slow_read(args: dict[str, Any], ctx: Any) -> ToolOutcome:
        await asyncio.sleep(SLOW)
        return ToolOutcome.ok(f"read {args.get('n')}")

    runtime.registry.register(
        ToolDefinition(
            name="slow_read",
            short_description="测试用慢只读工具",
            description="等待固定时长后返回",
            handler=_slow_read,
            source="builtin",
        )
    )
    return runtime


def _tool_messages(model: FakeModel, *, call: int = 1) -> list[dict[str, Any]]:
    request = model.requests[call]
    return [m for m in request if m.get("role") == "tool"]


# ----------------------------------------------------------------------
# 1. 结果上限
# ----------------------------------------------------------------------
async def test_default_result_limit_is_30kb() -> None:
    assert AppConfig().agent.max_tool_result_bytes == 30_000
    assert DEFAULT_MAX_RESULT_BYTES == 30_000


async def test_25kb_output_no_longer_persists(tmp_path: Path) -> None:
    text = "A" * 25_000
    guarded = guard_output(text, workspace=tmp_path, name="big", max_bytes=30_000)
    assert guarded.truncated is False
    assert guarded.persisted_file is None
    assert guarded.content == text


# ----------------------------------------------------------------------
# 2. 只读并发：墙钟接近单次
# ----------------------------------------------------------------------
async def test_readonly_tools_run_in_parallel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        loop_module, "PARALLEL_READONLY_TOOLS", frozenset({"slow_read"})
    )
    model = FakeModel()
    model.push(_two_reads())
    model.push(text_step("两个都读完了"))
    runtime = await _runtime_with_slow_read(tmp_path, model, parallel=True)
    try:
        started = time.monotonic()
        result = await runtime.runner_factory().run(
            "并发读取两个文件",
            agent_id="ctf-agent",
            tool_names=["slow_read"],
            max_iterations=3,
            is_sub_agent=True,
        )
        elapsed = time.monotonic() - started
        assert result.status == "completed"
        # 并发 ⇒ 约 1×SLOW；串行会是 2×SLOW。取 1.7× 作为分界
        assert elapsed < SLOW * 1.7, f"只读工具没有并发执行（耗时 {elapsed:.2f}s）"
    finally:
        await runtime.close()


async def test_results_are_ordered_by_call_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop_module, "PARALLEL_READONLY_TOOLS", frozenset({"slow_read"}))
    model = FakeModel()
    model.push(_two_reads())
    model.push(text_step("完成"))
    runtime = await _runtime_with_slow_read(tmp_path, model, parallel=True)
    try:
        await runtime.runner_factory().run(
            "顺序校验",
            agent_id="ctf-agent",
            tool_names=["slow_read"],
            max_iterations=3,
            is_sub_agent=True,
        )
        tool_msgs = _tool_messages(model, call=1)
        assert [m.get("tool_call_id") for m in tool_msgs] == ["c1", "c2"]
        assert "read 1" in str(tool_msgs[0].get("content"))
        assert "read 2" in str(tool_msgs[1].get("content"))
    finally:
        await runtime.close()


# ----------------------------------------------------------------------
# 3. 关闭开关 / 非白名单 → 串行
# ----------------------------------------------------------------------
async def test_switch_off_falls_back_to_serial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loop_module, "PARALLEL_READONLY_TOOLS", frozenset({"slow_read"}))
    model = FakeModel()
    model.push(_two_reads())
    model.push(text_step("完成"))
    runtime = await _runtime_with_slow_read(tmp_path, model, parallel=False)
    try:
        started = time.monotonic()
        await runtime.runner_factory().run(
            "串行校验",
            agent_id="ctf-agent",
            tool_names=["slow_read"],
            max_iterations=3,
            is_sub_agent=True,
        )
        elapsed = time.monotonic() - started
        assert elapsed >= SLOW * 1.7, f"关闭开关后仍在并发（耗时 {elapsed:.2f}s）"
    finally:
        await runtime.close()


async def test_write_tools_stay_serial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写账本类工具不在白名单里：即使开关打开也必须串行（顺序即因果）。"""
    monkeypatch.setattr(loop_module, "PARALLEL_READONLY_TOOLS", frozenset({"slow_read"}))
    runner = object.__new__(loop_module.AgentRunner)
    runner.config = AppConfig()
    assert runner._parallel_readonly(ToolCall(id="c1", name="slow_read", arguments={})) is True
    assert runner._parallel_readonly(ToolCall(id="c2", name="memory_write", arguments={})) is False
    assert runner._parallel_readonly(ToolCall(id="c3", name="bash", arguments={})) is False
