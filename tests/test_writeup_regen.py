"""WP 重新生成端点回归测试（2026-12-29）。

覆盖：
- 会话无黑板/执行记录时 409（防止凭空编造 WP）；
- 有证据时单次 LLM 调用重写 writeup.md 到**会话私有**工作区；
- 提示词包含黑板事实、执行记录、额外要求与「exp 脚本」规范；
- 额外要求为空时提示词明确「无额外要求」。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from ctfagent.models.types import ModelResponse
from ctfagent.runtime import Runtime
from tests.conftest import FakeModel, build_runtime


def _app_client(runtime: Runtime) -> httpx.AsyncClient:
    from ctfagent.app import create_app

    app = create_app(runtime.config)
    app.state.runtime = runtime
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def _seed_evidence(runtime: Runtime, conv_id: str) -> None:
    await runtime.repos.facts.upsert(
        f"conversation:{conv_id}",
        "recon.port",
        summary="8443 是 HTTPS 服务",
        body="nmap 扫描确认 8443 开放，证书 CN=target.local",
        tags=["recon"],
        conversation_id=conv_id,
    )
    await runtime.repos.executions.save(  # type: ignore[attr-defined]
        {
            "id": f"exec_{conv_id}",
            "conversation_id": conv_id,
            "tool_name": "shell",
            "command": "curl -sk https://target.local:8443/",
            "output": "Welcome",
            "status": "completed",
            "started_at": 0.0,
            "finished_at": 1.0,
        }
    )


@pytest.mark.asyncio
async def test_writeup_regen_requires_evidence(tmp_path: Path) -> None:
    runtime = await build_runtime(tmp_path, FakeModel())
    try:
        conv = await runtime.repos.conversations.create(title="无证据会话")
        async with _app_client(runtime) as ac:
            resp = await ac.post(f"/api/conversations/{conv['id']}/writeup/regenerate", json={})
            assert resp.status_code == 409
        assert runtime.model.calls == 0
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_writeup_regen_writes_conversation_workspace(tmp_path: Path) -> None:
    wp_md = "# 重新生成的 WP\n\n## 关键步骤\n\n详细分析…\n\n## exp 脚本\n\n```python\nprint('exp')\n```"
    model = FakeModel([ModelResponse(content=wp_md)])
    runtime = await build_runtime(tmp_path, model)
    try:
        conv = await runtime.repos.conversations.create(title="有证据会话")
        conv_id = conv["id"]
        await _seed_evidence(runtime, conv_id)
        async with _app_client(runtime) as ac:
            resp = await ac.post(
                f"/api/conversations/{conv_id}/writeup/regenerate",
                json={"extraRequirements": "exp 用 pwntools 编写"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["chars"] == len(wp_md)
            assert body["extraRequirements"] is True

        # 写入会话私有工作区（会话隔离语义：路径由 run_workspace 决定，与题目绑定无关）
        wp_path = runtime.config.run_workspace(None, conv_id) / "writeup.md"
        assert wp_path.is_file()
        assert "conversations" in str(wp_path)
        assert wp_path.read_text(encoding="utf-8") == wp_md

        # 提示词包含证据、额外要求与 exp 规范
        sent = json.dumps(model.requests[0], ensure_ascii=False)
        assert "recon.port" in sent
        assert "curl -sk" in sent
        assert "pwntools" in sent
        assert "exp 脚本" in sent and "详细的分析过程" in sent
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_writeup_regen_empty_extra_requirements(tmp_path: Path) -> None:
    model = FakeModel([ModelResponse(content="# WP")])
    runtime = await build_runtime(tmp_path, model)
    try:
        conv = await runtime.repos.conversations.create(title="空额外要求")
        await _seed_evidence(runtime, conv["id"])
        async with _app_client(runtime) as ac:
            resp = await ac.post(f"/api/conversations/{conv['id']}/writeup/regenerate", json={})
            assert resp.status_code == 200
            assert resp.json()["extraRequirements"] is False
        sent = json.dumps(model.requests[0], ensure_ascii=False)
        assert "无额外要求" in sent
    finally:
        await runtime.close()
