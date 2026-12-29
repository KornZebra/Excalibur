"""会话列表实时状态徽标与 FLAG 系统提醒回归测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from ctfagent.tools.builtin.flags import flag_submit
from ctfagent.tools.context import ToolContext

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB = REPO_ROOT / "web"


@pytest.mark.asyncio
async def test_tasks_overview_reports_active_conversations_and_flags(client, runtime) -> None:
    repos = runtime.repos
    conv_a = await repos.conversations.create(title="Running conv")
    conv_b = await repos.conversations.create(title="Solved conv")
    await repos.flags.add(value="flag{overview-done}", conversation_id=conv_b["id"])

    # steering 内存登记两个活跃会话
    runtime.steering._sessions[conv_a["id"]] = object()  # type: ignore[assignment]

    res = await client.get("/api/tasks/overview")
    assert res.status_code == 200
    data = res.json()
    assert conv_a["id"] in data["activeConversationIds"]
    assert conv_b["id"] not in data["activeConversationIds"]
    assert any(f["value"] == "flag{overview-done}" and f["conversationId"] == conv_b["id"]
               for f in data["recentFlags"])
    assert data["serverTime"] > 0


@pytest.mark.asyncio
async def test_flag_submit_progress_carries_flag_payload(runtime) -> None:
    repos = runtime.repos
    await repos.challenges.upsert({"id": "chal-notify", "name": "Notify Chal", "target": ""})
    conv = await repos.conversations.create(title="Notify Chal", challenge_id="chal-notify")
    events: list[tuple[str, dict]] = []

    async def emit(event_type: str, data: dict) -> None:
        events.append((event_type, data))

    ctx = ToolContext(
        config=runtime.config,
        repos=repos,
        registry=runtime.registry,
        execution_service=runtime.execution_service,
        conversation_id=conv["id"],
        challenge_id="chal-notify",
        emit=emit,
    )
    outcome = await flag_submit({"flag": "flag{notify-me}"}, ctx)
    assert outcome.ok
    progress = [d for t, d in events if t == "progress" and d.get("stage") == "flag"]
    assert len(progress) == 1
    assert progress[0]["value"] == "flag{notify-me}"
    assert progress[0]["conversationId"] == conv["id"]
    assert progress[0]["challengeId"] == "chal-notify"
    assert progress[0]["flagId"]


def test_frontend_status_badges_and_system_notification_wiring() -> None:
    app = (WEB / "js" / "app.js").read_text(encoding="utf-8")
    notify = (WEB / "js" / "notify.js").read_text(encoding="utf-8")
    css = (WEB / "css" / "style.css").read_text(encoding="utf-8")
    html = (WEB / "index.html").read_text(encoding="utf-8")

    # 图标素材来自 Lucide（ISC），已下载到本地
    assert (WEB / "assets" / "icons" / "loader-circle.svg").read_text(encoding="utf-8").startswith("<!-- @license lucide-static")
    assert (WEB / "assets" / "icons" / "circle-check.svg").read_text(encoding="utf-8").startswith("<!-- @license lucide-static")
    assert (WEB / "assets" / "icons" / "flag.svg").read_text(encoding="utf-8").startswith("<!-- @license lucide-static")

    assert 'js/notify.js' in html
    assert "url('/assets/icons/loader-circle.svg')" in css
    assert "url('/assets/icons/circle-check.svg')" in css
    assert "@keyframes conv-spin" in css

    assert "activeConversationIds" in app
    assert "/api/tasks/overview" in app
    assert "function statusBadge(conversation)" in app
    assert "startTasksPolling()" in app
    assert "handleFlagCaptured(d)" in app
    assert "d.stage === 'flag'" in app

    assert "new global.Notification('已解出 FLAG'" in notify
    assert "Notification.requestPermission()" in notify
    assert "function seed(flagIds)" in notify
    assert "DEDUPE_WINDOW_MS" in notify
    assert "CTFA.notify =" in notify
