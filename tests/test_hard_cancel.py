"""强停（hard cancel）回归测试：模型生成中与人工审批中都必须立即响应。"""

from __future__ import annotations

import asyncio

import pytest

from ctfagent.agent.hitl import HITLManager, HITLRequest
from ctfagent.config import AppConfig
from ctfagent.events import EventType

from .conftest import text_step, tool_call_step, wait_task_done, wait_until

pytestmark = pytest.mark.asyncio


async def test_hard_cancel_interrupts_model_call(client, runtime):
    """模型调用挂起时发强停：任务必须结束，且不能等模型自己返回。"""
    created = await client.post("/api/conversations", json={"title": "hard-cancel"})
    cid = created.json()["conversation"]["id"]

    entered = asyncio.Event()
    release = asyncio.Event()

    async def step1(m):
        entered.set()
        await release.wait()  # 模拟长流式生成；强停前绝不自行返回
        return tool_call_step()

    runtime.model.push(step1)
    runtime.model.push(text_step("不应被生成"))

    await client.post(f"/api/conversations/{cid}/messages", json={"text": "开始"})
    await wait_until(entered.is_set)

    resp = await client.post(f"/api/conversations/{cid}/cancel", json={"mode": "hard"})
    assert resp.status_code == 200
    assert resp.json()["mode"] == "hard"

    await wait_task_done(runtime, cid)
    assert not release.is_set(), "模型仍被挂起，说明任务是被强停打断的"

    done = [e for e in runtime.steering.hub(cid)._buffer if e[1] == EventType.TASK_DONE]
    assert done and done[-1][2]["reason"] == "cancelled"


async def test_hitl_approval_wait_respects_cancel_event():
    """人工审批等待期间置位 cancel_event，必须立即拒绝而不是等 120s 超时。"""
    manager = HITLManager(AppConfig().hitl)
    cancel = asyncio.Event()
    request = HITLRequest(
        id="hitl_cancel_probe",
        tool_call_id="call_1",
        tool_name="bash",
        arguments={},
        timeout_seconds=120,
        cancel_event=cancel,
    )

    task = asyncio.create_task(manager._await_decision(request))
    await asyncio.sleep(0)
    cancel.set()

    decision = await asyncio.wait_for(task, timeout=2.0)
    assert decision.rejected
    assert "停止" in decision.reason
    assert request.id not in manager._pending
