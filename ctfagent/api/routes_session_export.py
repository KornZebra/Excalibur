"""会话全量 JSONL 导出路由。

导出格式与项目既有的会话归档保持一致，每行一个 JSON 对象：
- ``session``：会话元数据、题目信息、附件清单与统计；
- ``message``：对话正文、思考过程（reasoning）、tool_calls、tool_call_id 等完整字段；
- ``tool_execution``：工具执行明细（命令、参数、输出、耗时等）；
- ``flag``：flag 提交记录。

支持通过 ``filename`` 指定下载文件名；未指定时按会话 ID 命名。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from ..runtime import Runtime
from .routes_agent import get_runtime

logger = logging.getLogger(__name__)
router = APIRouter(tags=["session-export"])

_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]+')
_MESSAGE_PAGE = 500


def _fmt_time(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def sanitize_export_filename(raw: str | None, conversation_id: str) -> str:
    """清洗用户指定的文件名；为空或非法时回退到 ``<conversation_id>.jsonl``。"""
    name = (raw or "").strip()
    if not name:
        return f"{conversation_id}.jsonl"
    name = _UNSAFE_FILENAME_RE.sub("_", name)
    name = name.strip(" ._")
    name = re.sub(r"\s+", " ", name)[:120].strip(" ._")
    if not name or name in (".", ".."):
        return f"{conversation_id}.jsonl"
    if not name.lower().endswith(".jsonl"):
        name += ".jsonl"
    return name


def _jsonl_line(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(", ", ": ")) + "\n"


def _message_record(row: dict[str, Any]) -> dict[str, Any]:
    created_ts = float(row.get("createdAt") or 0) / 1000.0
    rec: dict[str, Any] = {
        "type": "message",
        "id": row.get("id"),
        "seq": row.get("seq"),
        "role": row.get("role"),
        "name": row.get("name"),
        "created_at": _fmt_time(created_ts),
        "created_ts": created_ts,
        "content": row.get("content") or "",
        "tool_call_id": row.get("toolCallId"),
        "tool_calls": row.get("toolCalls") or [],
        "reasoning": row.get("reasoning") or "",
    }
    if row.get("deliveryStatus"):
        rec["delivery_status"] = row["deliveryStatus"]
    return rec


def _execution_record(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "tool_execution",
        "id": row.get("id"),
        "tool_name": row.get("toolName"),
        "agent_id": row.get("agentId"),
        "arguments": row.get("arguments") or {},
        "command": row.get("command") or "",
        "status": row.get("status"),
        "exit_code": row.get("exitCode"),
        "is_error": bool(row.get("isError")),
        "error": row.get("error"),
        "started_at": _fmt_time(row.get("startedAt")),
        "finished_at": _fmt_time(row.get("finishedAt")),
        "duration_ms": row.get("durationMs"),
        "persisted_file": row.get("persistedFile"),
        "output": row.get("output") or "",
    }


def _flag_record(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "flag",
        "value": row.get("value"),
        "format": row.get("format"),
        "validated": bool(row.get("validated")),
        "source": row.get("source"),
        "submitted_at": _fmt_time(row.get("submittedAt")),
    }


async def build_conversation_jsonl(
    runtime: Runtime, conversation_id: str, conversation: dict[str, Any]
) -> str:
    """组装会话的全量 JSONL 文本，失败时抛出原始异常由调用方处理。"""
    repos = runtime.repos

    # 全量分页读取消息，避免默认 limit 截断历史
    messages: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = await repos.messages.list(conversation_id, limit=_MESSAGE_PAGE, offset=offset)
        messages.extend(page)
        if len(page) < _MESSAGE_PAGE:
            break
        offset += _MESSAGE_PAGE

    # 附加信息读取失败不阻断对话/思考/工具调用的导出
    executions: list[dict[str, Any]] = []
    flags: list[dict[str, Any]] = []
    attachments: list[dict[str, Any]] = []
    challenge: dict[str, Any] | None = None
    try:
        executions = list(reversed(await repos.executions.list(conversation_id=conversation_id, limit=100000)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("导出工具执行记录失败：conversation=%s err=%s", conversation_id, exc)
    try:
        flags = await repos.flags.list(conversation_id=conversation_id, limit=100000)
    except Exception as exc:  # noqa: BLE001
        logger.warning("导出 flag 记录失败：conversation=%s err=%s", conversation_id, exc)
    try:
        attachments = await repos.attachments.list(conversation_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("导出附件清单失败：conversation=%s err=%s", conversation_id, exc)
    try:
        challenge_id = conversation.get("challengeId") or conversation_id
        raw_challenge = await repos.challenges.get(challenge_id)
        if raw_challenge:
            challenge = {
                "id": raw_challenge.get("id"),
                "name": raw_challenge.get("name"),
                "category": raw_challenge.get("category"),
                "points": raw_challenge.get("points") or 0,
                "description": raw_challenge.get("description") or "",
                "target": raw_challenge.get("target") or "",
                "flag_pattern": raw_challenge.get("flagPattern") or "",
                "attachments": raw_challenge.get("attachments") or [],
            }
    except Exception as exc:  # noqa: BLE001
        logger.warning("导出题目信息失败：conversation=%s err=%s", conversation_id, exc)

    uploaded_attachments = [
        {
            "filename": a.get("filename"),
            "size": a.get("size"),
            "mime": a.get("mime"),
            "sha256": a.get("sha256"),
            "stored_path": a.get("storedPath"),
            "created_at": a.get("createdAt") or "",
        }
        for a in attachments
    ]
    header = {
        "type": "session",
        "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "conversation_id": conversation_id,
        "title": conversation.get("title") or "",
        "created_at": _fmt_time(conversation.get("createdAt")),
        "updated_at": _fmt_time(conversation.get("updatedAt")),
        "challenge": challenge,
        "uploaded_attachments": uploaded_attachments,
        "stats": {
            "messages": len(messages),
            "tool_executions": len(executions),
            "flags": len(flags),
        },
    }
    lines = [_jsonl_line(header)]
    lines.extend(_jsonl_line(_message_record(m)) for m in messages)
    lines.extend(_jsonl_line(_execution_record(e)) for e in executions)
    lines.extend(_jsonl_line(_flag_record(f)) for f in flags)
    return "".join(lines)


@router.get("/api/conversations/{conversation_id}/export", summary="导出会话全量 JSONL")
async def export_conversation_jsonl(
    conversation_id: str,
    request: Request,
    filename: str | None = None,
) -> Response:
    """导出当前会话的对话、思考过程、工具调用与执行记录等全部内容。"""
    runtime = get_runtime(request)
    conversation = await runtime.repos.conversations.get(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{conversation_id}")
    try:
        payload = await build_conversation_jsonl(runtime, conversation_id, conversation)
    except Exception as exc:  # noqa: BLE001
        logger.exception("导出会话 JSONL 失败：conversation=%s", conversation_id)
        raise HTTPException(status_code=500, detail=f"导出会话失败：{exc}") from exc

    name = sanitize_export_filename(filename, conversation_id)
    ascii_name = name if name.isascii() else f"{conversation_id}.jsonl"
    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"
    return Response(
        content=payload.encode("utf-8"),
        media_type="application/x-ndjson; charset=utf-8",
        headers={
            "Content-Disposition": disposition,
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
            "X-Export-Filename": quote(name, safe=""),
        },
    )


__all__ = ["router", "sanitize_export_filename", "build_conversation_jsonl"]
