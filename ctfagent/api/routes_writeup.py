"""会话 WP（writeup）下载路由：查询元信息 + 下载 Markdown / Word 两种格式。

WP 来源即 ``report_generate`` 写入工作区的 ``writeup.md``（绑定题目在题目工作区，
未绑定题目在会话私有工作区），本路由只做读取与格式转换，不调用 LLM。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from ..runtime import Runtime
from ..writeup_export import (
    markdown_to_docx,
    resolve_writeup,
    writeup_preview,
    writeup_title,
)
from .routes_agent import get_runtime

logger = logging.getLogger(__name__)
router = APIRouter(tags=["writeup"])

DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def _download_url(conversation_id: str, fmt: str) -> str:
    return f"/api/conversations/{quote(conversation_id, safe='')}/writeup/download?format={fmt}"


def _download_basename(conversation: dict[str, Any]) -> str:
    title = _UNSAFE_FILENAME_RE.sub(" ", str(conversation.get("title") or "")).strip()
    title = re.sub(r"\s+", " ", title)[:60].strip()
    return f"{title or 'writeup'}-WP"


async def _get_conversation_or_404(runtime: Runtime, conversation_id: str) -> dict[str, Any]:
    conversation = await runtime.repos.conversations.get(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{conversation_id}")
    return conversation


@router.get("/api/conversations/{conversation_id}/writeup", summary="查询会话 WP（writeup）元信息")
async def get_writeup(conversation_id: str, request: Request) -> dict[str, Any]:
    """返回该会话是否已生成 WP、标题/大小/更新时间，以及 md / docx 下载地址与预览文本。"""
    runtime = get_runtime(request)
    conversation = await _get_conversation_or_404(runtime, conversation_id)
    path = resolve_writeup(runtime.config.workspace_root, conversation)
    base = {
        "conversationId": conversation_id,
        "download": {"md": _download_url(conversation_id, "md"), "docx": _download_url(conversation_id, "docx")},
    }
    if path is None:
        return {
            **base,
            "available": False,
            "reason": "该会话尚未生成 WP（writeup.md）",
        }

    stat = path.stat()
    try:
        markdown = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:  # noqa: BLE001 - 读取失败按不可用处理，避免 500
        logger.warning("读取 writeup 失败：%s（%s）", path, exc)
        return {**base, "available": False, "reason": "WP 文件读取失败"}

    preview, truncated = writeup_preview(markdown)
    return {
        **base,
        "available": True,
        "filename": path.name,
        "title": writeup_title(markdown, fallback=str(conversation.get("title") or "CTF Writeup")),
        "size": stat.st_size,
        "updatedAt": int(stat.st_mtime * 1000),
        "preview": preview,
        "truncated": truncated,
    }


@router.get("/api/conversations/{conversation_id}/writeup/download", summary="下载会话 WP（md / docx）")
async def download_writeup(
    conversation_id: str,
    request: Request,
    format: Literal["md", "docx"] = Query("md", description="下载格式：md（Markdown）或 docx（Word）"),
) -> Any:
    runtime = get_runtime(request)
    conversation = await _get_conversation_or_404(runtime, conversation_id)
    path = resolve_writeup(runtime.config.workspace_root, conversation)
    if path is None:
        raise HTTPException(status_code=404, detail="该会话尚未生成 WP（writeup.md），请先在会话中生成 writeup")
    try:
        markdown = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:  # noqa: BLE001
        logger.warning("读取 writeup 失败：%s（%s）", path, exc)
        raise HTTPException(status_code=500, detail="WP 文件读取失败") from exc

    basename = _download_basename(conversation)
    common_headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
    if format == "md":
        return FileResponse(
            path,
            media_type="text/markdown; charset=utf-8",
            filename=f"{basename}.md",
            headers=common_headers,
        )

    try:
        blob = markdown_to_docx(markdown, title=writeup_title(markdown, fallback=basename))
    except Exception as exc:  # noqa: BLE001 - 转换失败返回可读错误，不把堆栈抛给前端
        logger.exception("WP 转 Word 失败：conversation=%s path=%s", conversation_id, path)
        raise HTTPException(status_code=500, detail=f"生成 Word 文档失败：{exc}") from exc

    docx_name = f"{basename}.docx"
    disposition = f"attachment; filename=\"writeup.docx\"; filename*=UTF-8''{quote(docx_name, safe='')}"
    return Response(
        content=blob,
        media_type=DOCX_MEDIA_TYPE,
        headers={"Content-Disposition": disposition, **common_headers},
    )


__all__ = ["router"]
