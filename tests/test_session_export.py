"""会话全量 JSONL 导出接口与前端接线测试。"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import unquote

import pytest

from ctfagent.api.routes_session_export import sanitize_export_filename
from ctfagent.models.types import ChatMessage, ModelResponse, ToolCall

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_model_response_to_message_preserves_reasoning():
    """模型响应转落库消息必须携带完整 reasoning，且不会回灌到 OpenAI 请求体。"""
    resp = ModelResponse(
        content="结论",
        reasoning="第一步分析偏移\n第二步验证约束",
        tool_calls=[ToolCall(id="call_1", name="bash", arguments={"command": "ls"})],
    )
    msg = resp.to_message()
    assert msg.reasoning == "第一步分析偏移\n第二步验证约束"
    assert "reasoning" not in msg.to_openai()


def test_sanitize_export_filename():
    assert sanitize_export_filename(None, "conv_abc") == "conv_abc.jsonl"
    assert sanitize_export_filename("   ", "conv_abc") == "conv_abc.jsonl"
    assert sanitize_export_filename("我的分析", "conv_abc") == "我的分析.jsonl"
    assert sanitize_export_filename("result.jsonl", "conv_abc") == "result.jsonl"
    assert sanitize_export_filename("../../etc/passwd", "conv_abc") == "etc_passwd.jsonl"
    assert sanitize_export_filename("..", "conv_abc") == "conv_abc.jsonl"
    assert sanitize_export_filename('.hidden:file<1>', "conv_abc") == "hidden_file_1.jsonl"


@pytest.mark.asyncio
async def test_export_conversation_jsonl_full_content(client, runtime):
    cid = "conv_export_demo"
    await runtime.repos.conversations.create(conversation_id=cid, title="导出测试")
    await runtime.repos.messages.append(
        cid, ChatMessage.user("请分析附件并给出 flag")
    )
    await runtime.repos.messages.append(
        cid,
        ChatMessage(
            role="assistant",
            content="我先调用工具查看文件。",
            reasoning="需要先确认目录结构与文件类型，再决定分析路径。",
            tool_calls=[ToolCall(id="call_1", name="bash", arguments={"command": "ls -la"})],
        ),
    )
    await runtime.repos.messages.append(
        cid, ChatMessage.tool("call_1", "总用量 8\n-rw-r--r-- 1 kali kali 42 flag.txt", name="bash")
    )
    await runtime.repos.messages.append(
        cid, ChatMessage.assistant("最终结论：flag{demo}")
    )
    await runtime.repos.executions.save(
        {
            "id": "exec_1",
            "conversation_id": cid,
            "tool_name": "bash",
            "arguments": {"command": "ls -la"},
            "command": "ls -la",
            "status": "completed",
            "exit_code": 0,
            "output": "flag.txt",
            "started_at": 1798460000.0,
            "finished_at": 1798460000.1,
            "duration_ms": 100,
        }
    )
    await runtime.repos.flags.add(
        value="flag{demo}", conversation_id=cid, fmt="flag", validated=True, source="agent"
    )

    resp = await client.get(f"/api/conversations/{cid}/export")
    assert resp.status_code == 200
    assert "application/x-ndjson" in resp.headers["content-type"]
    assert f"{cid}.jsonl" in resp.headers["content-disposition"]

    rows = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    assert [r["type"] for r in rows] == ["session", "message", "message", "message", "message", "tool_execution", "flag"]
    assert rows[0]["conversation_id"] == cid
    assert rows[0]["stats"] == {"messages": 4, "tool_executions": 1, "flags": 1}

    assistant = rows[2]
    assert assistant["reasoning"] == "需要先确认目录结构与文件类型，再决定分析路径。"
    assert assistant["tool_calls"][0]["name"] == "bash"
    assert assistant["tool_calls"][0]["id"] == "call_1"
    assert rows[3]["role"] == "tool"
    assert rows[3]["tool_call_id"] == "call_1"
    assert "flag.txt" in rows[3]["content"]
    assert rows[5]["tool_name"] == "bash"
    assert rows[6]["value"] == "flag{demo}"


@pytest.mark.asyncio
async def test_export_custom_filename_and_sanitization(client, runtime):
    cid = "conv_export_names"
    await runtime.repos.conversations.create(conversation_id=cid)
    await runtime.repos.messages.append(cid, ChatMessage.user("你好"))

    resp = await client.get(f"/api/conversations/{cid}/export", params={"filename": "  我的解题记录  "})
    assert resp.status_code == 200
    assert unquote(resp.headers["x-export-filename"]) == "我的解题记录.jsonl"
    assert "filename*=UTF-8''" in resp.headers["content-disposition"]

    resp2 = await client.get(f"/api/conversations/{cid}/export", params={"filename": "../escape/name"})
    assert resp2.status_code == 200
    assert unquote(resp2.headers["x-export-filename"]) == "escape_name.jsonl"
    assert "../" not in resp2.headers["content-disposition"]


@pytest.mark.asyncio
async def test_export_all_messages_beyond_single_page(client, runtime):
    cid = "conv_export_many"
    await runtime.repos.conversations.create(conversation_id=cid)
    for i in range(505):
        await runtime.repos.messages.append(cid, ChatMessage.user(f"第 {i} 条"))
    resp = await client.get(f"/api/conversations/{cid}/export")
    assert resp.status_code == 200
    rows = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    assert rows[0]["stats"]["messages"] == 505
    assert rows[-1]["content"] == "第 504 条"


@pytest.mark.asyncio
async def test_export_unknown_conversation_404(client):
    resp = await client.get("/api/conversations/conv_missing/export")
    assert resp.status_code == 404


def test_session_export_frontend_wiring():
    index = (REPO_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    api = (REPO_ROOT / "web" / "js" / "api.js").read_text(encoding="utf-8")
    app = (REPO_ROOT / "web" / "js" / "app.js").read_text(encoding="utf-8")
    assert 'data-tab="export"' in index and ">会话导出</button>" in index
    assert 'data-pane="export"' in index
    assert 'id="export-filename"' in index and 'id="export-download"' in index
    assert "sessionExportUrl: function" in api
    assert "downloadSessionExport" in app and "renderSessionExport" in app
