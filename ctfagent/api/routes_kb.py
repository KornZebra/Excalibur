"""知识库（KB）API：导入 / 检索 / 管理。

- ``POST /api/kb/import``：导入 md 正文（手动粘贴或文件文本）
- ``POST /api/kb/from-session/{conversation_id}``：会话 WP 一键导入（前端右侧栏按钮）
- ``GET  /api/kb``：列表（可按 category 过滤）
- ``GET  /api/kb/search?q=``：检索摘要卡
- ``GET  /api/kb/{doc_id}/raw``：下载原始 md（人工查看用，不脱敏）
- ``DELETE /api/kb/{doc_id}``：删除（含正文文件）
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..kb.ingest import ingest_markdown
from ..writeup_export import resolve_writeup
from .routes_agent import get_runtime

logger = logging.getLogger(__name__)
router = APIRouter(tags=["kb"])

MAX_IMPORT_CHARS = 2_000_000


class KbImportRequest(BaseModel):
    content: str = Field(..., description="writeup Markdown 正文")
    filename: str = Field(default="", description="原始文件名（标题兜底）")
    title: str = Field(default="", description="自定义标题（缺省取首个一级标题）")
    category: str = Field(default="", description="强制分类（缺省自动推断）")


def _check_import_text(content: str) -> str:
    text = (content or "").replace("\r\n", "\n").strip()
    if not text:
        raise HTTPException(status_code=400, detail="导入内容为空")
    if len(text) > MAX_IMPORT_CHARS:
        raise HTTPException(status_code=413, detail=f"内容超长（最多 {MAX_IMPORT_CHARS} 字符）")
    return text


@router.post("/api/kb/import", summary="导入 md writeup 到知识库")
async def import_kb_doc(payload: KbImportRequest, request: Request) -> dict[str, Any]:
    runtime = get_runtime(request)
    text = _check_import_text(payload.content)
    try:
        parsed = ingest_markdown(
            text,
            filename=payload.filename,
            title=payload.title,
            category=payload.category,
            source_type="external",
            source_ref=payload.filename,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    existing = await runtime.repos.kb.find_by_sha(parsed["sha256"])
    if existing is not None:
        return {"duplicate": True, "doc": existing}
    doc = await runtime.repos.kb.add(
        title=parsed["title"],
        category=parsed["category"],
        tags=parsed["tags"],
        summary=parsed["summary"],
        source_type=parsed["source_type"],
        source_ref=parsed["source_ref"],
        sha256=parsed["sha256"],
        body=parsed["body"],
    )
    logger.info("知识库导入：%s（%s/%s，%d 字符）", doc["id"], doc["category"], "/".join(doc["tags"]), doc["chars"])
    return {"duplicate": False, "doc": doc}


@router.post("/api/kb/from-session/{conversation_id}", summary="会话 WP 一键导入知识库")
async def import_from_session(conversation_id: str, request: Request) -> dict[str, Any]:
    runtime = get_runtime(request)
    conversation = await runtime.repos.conversations.get(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{conversation_id}")
    path = resolve_writeup(runtime.config.workspace_root, conversation)
    if path is None:
        raise HTTPException(status_code=404, detail="该会话尚未生成 WP（writeup.md），请先在会话中生成 writeup")
    try:
        text = _check_import_text(path.read_text(encoding="utf-8", errors="replace"))
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"WP 文件读取失败：{exc}") from exc

    challenge_id = conversation.get("challengeId")
    category = ""
    if challenge_id:
        challenge = await runtime.repos.challenges.get(challenge_id)
        if challenge:
            category = str(challenge.get("category") or "")
    try:
        parsed = ingest_markdown(
            text,
            filename=path.name,
            source_type="session_wp",
            source_ref=conversation_id,
            category=category,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    existing = await runtime.repos.kb.find_by_sha(parsed["sha256"])
    if existing is not None:
        return {"duplicate": True, "doc": existing}
    doc = await runtime.repos.kb.add(
        title=parsed["title"],
        category=parsed["category"],
        tags=parsed["tags"],
        summary=parsed["summary"],
        source_type=parsed["source_type"],
        source_ref=parsed["source_ref"],
        sha256=parsed["sha256"],
        body=parsed["body"],
    )
    logger.info("会话 WP 已导入知识库：%s（conversation=%s）", doc["id"], conversation_id)
    return {"duplicate": False, "doc": doc}


@router.get("/api/kb", summary="知识库文档列表")
async def list_kb(
    request: Request,
    category: str = Query("", description="按分类过滤"),
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    runtime = get_runtime(request)
    docs = await runtime.repos.kb.list(limit=limit, category=category)
    return {
        "docs": docs,
        "total": len(docs),
        "categories": sorted({d["category"] for d in docs}),
    }


@router.get("/api/kb/search", summary="知识库检索（摘要卡）")
async def search_kb(
    request: Request,
    q: str = Query(..., min_length=1, description="检索词"),
    category: str = Query("", description="按分类过滤"),
    tag: str = Query("", description="按技术标签过滤"),
    limit: int = Query(5, ge=1, le=20),
) -> dict[str, Any]:
    runtime = get_runtime(request)
    docs = await runtime.repos.kb.search(q, limit=limit, category=category, tag=tag)
    for doc in docs:
        await runtime.repos.kb.bump_hits(doc["id"])
    return {"query": q, "hits": len(docs), "docs": docs}


@router.get("/api/kb/{doc_id}/raw", summary="下载知识库原始 md（人工查看，不脱敏）")
async def download_kb_raw(doc_id: str, request: Request) -> Any:
    from fastapi.responses import FileResponse

    runtime = get_runtime(request)
    doc = await runtime.repos.kb.get(doc_id)
    if doc is None:
        raise HTTPException(status_code=404, detail=f"知识库文档不存在：{doc_id}")
    path = runtime.repos.kb.body_path(doc_id)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="正文文件缺失")
    return FileResponse(path, media_type="text/markdown; charset=utf-8", filename=f"{doc['title'] or doc_id}.md")


@router.delete("/api/kb/{doc_id}", summary="删除知识库文档（含正文文件）")
async def delete_kb_doc(doc_id: str, request: Request) -> dict[str, Any]:
    runtime = get_runtime(request)
    ok = await runtime.repos.kb.delete(doc_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"知识库文档不存在：{doc_id}")
    return {"ok": True, "id": doc_id}


__all__ = ["router"]
