"""P0-1：宿主持有的长时研究闭环与证据链强制校验测试。"""

from __future__ import annotations

import json

import pytest

from ctfagent.agent.context import ContextPolicy, compress_messages, reduce_history
from ctfagent.agent.research_state import (
    ResearchConfig,
    ResearchController,
    ResearchMemory,
    redact_research_text,
)
from ctfagent.models.types import ChatMessage, ToolCall

from .conftest import FakeModel, build_runtime, text_step, tool_call_step


def _controller(tmp_path, **config_kwargs) -> ResearchController:
    cfg = ResearchConfig(**config_kwargs)
    return ResearchController(
        memory=ResearchMemory(tmp_path / ".research", cfg),
        config=cfg,
        objective="取得并验证 flag",
    )


def test_redact_research_text_removes_credentials() -> None:
    raw = 'api_key="sk-abcdefghijklmnopqrstuvwxyz" Authorization: Bearer eyJhbGciOiJIUzI1NiJ9 password: hunter2 flag{ok}'
    clean = redact_research_text(raw)
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in clean
    assert "eyJhbGciOiJIUzI1NiJ9" not in clean
    assert "hunter2" not in clean
    assert "flag{ok}" in clean


def test_evidence_observe_redacts_and_verifies_health(tmp_path) -> None:
    memory = ResearchMemory(tmp_path / ".research")
    ev_id = memory.observe_tool(
        "bash",
        {"cmd": "cat config.yaml"},
        'api_key: "sk-abcdefghijklmnop123456" and flag{demo}',
    )
    assert ev_id == "t000001"
    assert memory.evidence_health(ev_id) == "current"
    body = memory.observation_body(ev_id)
    assert body is not None
    assert "sk-abcdefghijklmnop123456" not in body["result"]
    assert "flag{demo}" in body["result"]

    path = tmp_path / ".research" / memory.get_observation(ev_id)["path"]
    path.write_text("{}", encoding="utf-8")
    assert memory.evidence_health(ev_id) == "changed"
    path.unlink()
    assert memory.evidence_health(ev_id) == "missing"
    assert memory.evidence_health("t999999") == "unknown"


def test_record_and_recall_validate_references(tmp_path) -> None:
    memory = ResearchMemory(tmp_path / ".research")
    ev = memory.observe_tool("bash", {"cmd": "file target"}, "ELF 64-bit")
    entry = memory.record_entry(
        kind="fact", summary="目标为 64 位 ELF", evidence_ids=[ev]
    )
    assert entry["id"] == "r000001"
    route = memory.record_entry(
        kind="failed_route", summary="直接 strings 无关键线索", evidence_ids=[ev]
    )
    next_step = memory.record_entry(
        kind="next_step", summary="反汇编 main 校验分支", depends_on=[route["id"]]
    )
    assert next_step["depends_on"] == [route["id"]]

    with pytest.raises(ValueError, match="未知 depends_on"):
        memory.record_entry(kind="fact", summary="bad", depends_on=["r999999"])
    with pytest.raises(ValueError, match="证据 .* 不存在或已变化"):
        memory.record_entry(kind="fact", summary="bad", evidence_ids=["t999999"])

    recalled = memory.recall(kind="failed_route")
    assert any(e["id"] == route["id"] for e in recalled["entries"])
    summary = memory.context_summary()
    assert "反汇编 main 校验分支" in summary
    assert "直接 strings 无关键线索" in summary


def test_status_gate_requires_fresh_success_evidence(tmp_path) -> None:
    ctrl = _controller(tmp_path)
    old_id = ctrl.memory.observe_tool("bash", {}, "旧运行证据")
    ctrl2 = _controller(tmp_path)
    fresh_ok = ctrl2.memory.observe_tool("bash", {}, "真实成功输出")
    fresh_err = ctrl2.memory.observe_tool("bash", {}, "[TOOL_ERROR] 失败", is_error=True)

    assert ctrl2.seal(status="completed", summary="无证据", evidence_ids=[])
    assert ctrl2.seal(status="completed", summary="旧证据", evidence_ids=[old_id])
    assert ctrl2.seal(status="completed", summary="失败证据", evidence_ids=[fresh_err])
    assert ctrl2.seal(status="blocked", summary="没思路", blocker="missing_input") is not None
    assert ctrl2.seal(
        status="blocked", summary="缺附件", blocker="missing_input", resume_when="用户补充附件"
    ) is None
    assert ctrl2.sealed_reply() is not None

    ctrl2.seal(status="active", summary="继续")
    assert ctrl2.seal(
        status="completed", summary="已取得 flag", evidence_ids=[fresh_ok]
    ) is None
    assert ctrl2.status == "completed"


def test_continuation_stalls_after_three_empty_checks(tmp_path) -> None:
    ctrl = _controller(tmp_path, max_idle_stops=3)
    for _ in range(2):
        hint, reason = ctrl.continuation()
        assert reason is None
        assert "目标尚未通过完成检查" in hint
    hint, reason = ctrl.continuation()
    assert hint is None
    assert reason == "stalled"
    assert ctrl.status == "stalled"


def test_research_memory_persists_across_runs(tmp_path) -> None:
    """断点续研（P2）：上一次运行的失败路线/下一步在新运行中可直接回查。"""
    # ---- 运行 1：记录证据与失败路线后收尾 ----
    run1 = _controller(tmp_path)
    ev = run1.memory.observe_tool("bash", {"cmd": "strings dump.bin"}, "无关键线索")
    route = run1.memory.record_entry(
        kind="failed_route", summary="strings 直接搜索无果", evidence_ids=[ev]
    )
    run1.memory.record_entry(kind="next_step", summary="改用 binwalk 分卷提取", depends_on=[route["id"]])
    run1.seal(
        status="blocked", summary="缺题目附件", blocker="missing_input", resume_when="用户补充附件后续研"
    )
    assert run1.status == "blocked"

    # ---- 运行 2：同一工作区的新控制器（模拟会话重新拉起）----
    run2 = _controller(tmp_path)
    summary = run2.memory.context_summary()
    assert "strings 直接搜索无果" in summary
    assert "改用 binwalk 分卷提取" in summary
    recalled = run2.memory.recall(kind="failed_route")
    assert any("strings" in e["summary"] for e in recalled["entries"])
    # 封印结论只在携带证据时落账本（blocked 且无 evidence_ids 不写）——但失败路线
    # 与下一步在两次运行之间始终可回查，这就是断点续研的凭据
    facts = run2.memory.recall(kind="fact")
    assert facts["entries"] == []


def test_request_budget_exhausted(tmp_path) -> None:
    ctrl = _controller(tmp_path, max_requests=2)
    assert ctrl.on_request() is None
    assert ctrl.on_request() is None
    assert ctrl.on_request() == "共享模型请求预算已用完（2 次），证据与下一步已保留"
    assert ctrl.status == "budget_exhausted"


async def test_agent_runner_research_loop_end_to_end(tmp_path) -> None:
    model = FakeModel()
    runtime = await build_runtime(tmp_path, model)
    try:
        runtime.config.agent.research_enabled = True
        model.push(tool_call_step(call_id="c1", name="noop"))
        model.push(text_step("我认为已经解出来了"))
        model.push(
            tool_call_step(
                call_id="c2",
                name="research_status",
            )
        )
        # 为 research_status 提供参数：直接替换最后一步为带 arguments 的响应
        model.steps[-1] = model.steps[-1].model_copy(
            update={
                "tool_calls": [
                    ToolCall(
                        id="c2",
                        name="research_status",
                        arguments={
                            "status": "completed",
                            "summary": "已通过 noop 证据确认结论",
                            "evidence_ids": ["t000001"],
                        },
                    )
                ]
            }
        )
        runner = runtime.runner_factory()
        result = await runner.run("取得并验证 flag", agent_id="ctf-agent")
        assert result.status == "completed"
        assert "已通过 noop 证据确认结论" in result.content
        assert len(model.requests) == 3  # 封印后本地收口，不额外请求模型
        # 纯文本后注入了续研提示，并携带本次工具证据编号
        joined = "\n".join(str(m.get("content") or "") for m in model.requests[2])
        assert "目标尚未通过完成检查" in joined
        assert "t000001" in joined
        # 工具证据与状态持久化在会话私有 .research 目录
        research_root = runtime.config.run_workspace(None, result.conversation_id) / ".research"
        state = json.loads((research_root / "state.json").read_text(encoding="utf-8"))
        assert state["observations"][0]["id"] == "t000001"
        assert state["observations"][0]["tool"] == "noop"
        assert len(state["entries"]) >= 1
    finally:
        await runtime.close()


def test_compression_preserves_research_routes_and_tool_pairing(tmp_path) -> None:
    from ctfagent.models.history import repair_tool_pairing

    ctrl = _controller(tmp_path)
    ev = ctrl.memory.observe_tool("bash", {"cmd": "checksec ./bin"}, "NX enabled, PIE disabled")
    ctrl.memory.record_entry(kind="failed_route", summary="ret2libc 因缺少 libc 偏移失败", evidence_ids=[ev])
    ctrl.memory.record_entry(kind="next_step", summary="尝试 one_gadget 结合栈迁移")

    messages = [ChatMessage.system("你是解题代理")]
    for i in range(10):
        messages.append(ChatMessage.user(f"第 {i} 轮用户消息 " + "x" * 200))
        messages.append(
            ChatMessage.assistant(
                f"第 {i} 轮分析 " + "y" * 200,
                tool_calls=[ToolCall(id=f"c{i}", name="bash", arguments={"cmd": "echo hi"})],
            )
        )
        messages.append(ChatMessage.tool(f"c{i}", "z" * 2500, name="bash"))
    messages.append(ChatMessage.user("继续"))

    reduced = reduce_history(messages, policy=ContextPolicy(max_history_messages=10, keep_recent_messages=4))
    placeholders = [m.content for m in reduced if m.role == "tool" and m.reduced]
    assert placeholders and any("research_recall" in p for p in placeholders)

    compressed = compress_messages(
        messages,
        target_tokens=1500,
        policy=ContextPolicy(compressed_tool_chars=120),
        research_summary=ctrl.memory.context_summary(),
    )
    head = compressed[0].content
    assert "ret2libc 因缺少 libc 偏移失败" in head
    assert "尝试 one_gadget 结合栈迁移" in head
    assert "research_recall" in head
    repaired = repair_tool_pairing(compressed)
    assistant_with_calls = [m for m in repaired if m.role == "assistant" and m.tool_calls]
    assert len(assistant_with_calls) >= 1
