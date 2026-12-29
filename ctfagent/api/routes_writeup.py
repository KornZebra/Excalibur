"""会话 WP（writeup）路由：查询元信息 + 下载 Markdown / Word + LLM 重新生成。

WP 来源即 ``report_generate`` 写入工作区的 ``writeup.md``（一律会话私有工作区），
本路由做读取、格式转换，以及**不启动 Agent 任务**的单次 LLM 重新生成
（基于会话黑板/执行记录/flag/旧 WP 底稿 + 可选的额外要求）。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from ..models.types import ChatMessage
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

#: 重新生成的 WP 规范（每一步详细分析 + 末尾完整可运行 exp 脚本）
REGEN_SPEC = """写作规范（必须全部满足）：
1. 「关键步骤」的每一步都要有**详细的分析过程**：假设 → 依据（引用黑板事实或命令输出）→ 具体操作 → 观察到的结果 → 得出的结论；不允许只写命令不写推理。
2. 保留关键命令与其真实输出（截取有信息量的部分），保证步骤可复现。
3. 文末必须附「完整可运行的 exp 脚本」小节：单文件脚本（Python 优先，pwntools/requests 按需），包含目标地址/参数的占位常量与注释说明，可直接保存为 exp.py 运行；脚本逻辑必须与文中利用链一致。
4. 输出 Markdown 正文本身（以 # 一级标题开头），不要输出任何额外解释或围栏包裹。"""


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


# ---------------------------------------------------------------------------
# 重新生成（单次 LLM 调用，不启动 Agent 任务）
# ---------------------------------------------------------------------------
class WriteupRegenRequest(BaseModel):
    """WP 重新生成请求体；``extra_requirements`` 为空表示无额外要求。"""

    model_config = {"populate_by_name": True}

    extra_requirements: str = Field(
        default="",
        alias="extraRequirements",
        description="额外要求（可选，如补充侧信道细节）",
    )


def _clip(text: Any, limit: int) -> str:
    s = str(text or "").strip()
    return s if len(s) <= limit else s[:limit] + "…（已截断）"


@router.post(
    "/api/conversations/{conversation_id}/writeup/regenerate",
    summary="重新生成会话 WP（单次 LLM 调用，基于黑板/执行记录/旧 WP）",
)
async def regenerate_writeup(
    conversation_id: str, payload: WriteupRegenRequest, request: Request
) -> dict[str, Any]:
    runtime = get_runtime(request)
    conversation = await _get_conversation_or_404(runtime, conversation_id)

    challenge_id = str(conversation.get("challengeId") or "").strip()
    challenge = await runtime.repos.challenges.get(challenge_id) if challenge_id else None
    facts = await runtime.repos.facts.list(f"conversation:{conversation_id}", limit=200)
    executions = await runtime.repos.executions.list(conversation_id=conversation_id, limit=200)
    flags = await runtime.repos.flags.list(conversation_id=conversation_id, limit=50)

    if not facts and not executions:
        raise HTTPException(status_code=409, detail="该会话没有黑板事实或执行记录，无法重新生成 WP；请先在会话中解题")

    previous = resolve_writeup(runtime.config.workspace_root, conversation)
    previous_md = ""
    if previous is not None:
        try:
            previous_md = previous.read_text(encoding="utf-8", errors="replace")[:30_000]
        except OSError:
            previous_md = ""

    lines: list[str] = ["## 题目元数据"]
    if challenge:
        lines += [
            f"- 题目：{challenge.get('name')}",
            f"- 分类：{challenge.get('category')} · 分值：{challenge.get('points')}",
            f"- 目标：{challenge.get('target') or '(未登记)'}",
        ]
        if challenge.get("description"):
            lines.append(f"- 描述：{_clip(challenge['description'], 1500)}")
    else:
        lines.append(f"- （未绑定题目；会话标题：{conversation.get('title')}）")

    lines += ["", "## 黑板事实（本会话，已确认结论）"]
    for fact in facts[:60]:
        lines.append(
            f"- [{fact.get('key')}] {_clip(fact.get('summary'), 300)}"
            + (f"\n  细节：{_clip(fact.get('body'), 1200)}" if fact.get("body") else "")
        )
    if not facts:
        lines.append("- （无）")

    lines += ["", "## 工具执行记录（按时间序）"]
    shown = 0
    for record in executions:
        if str(record.get("status") or "") != "completed" or not str(record.get("command") or "").strip():
            continue
        shown += 1
        if shown > 40:
            break
        lines.append(
            f"- {record.get('toolName')}: `{_clip(record.get('command'), 300)}`"
            + (f"\n  输出：{_clip(record.get('output'), 500)}" if record.get("output") else "")
        )
    if not shown:
        lines.append("- （无可复现命令记录）")

    lines += ["", "## flag 记录"]
    for row in flags[:20]:
        mark = "通过" if row.get("validated") else "未通过"
        lines.append(f"- `{row.get('value')}`（{mark}，source={row.get('source') or '-'}）")
    if not flags:
        lines.append("- （无）")

    if previous_md:
        lines += ["", "## 旧版 WP 底稿（可沿用其结构与正确内容，修正遗漏与错误）", "", previous_md]

    extra = (payload.extra_requirements or "").strip()
    lines += ["", "## 额外要求", "", extra if extra else "（无额外要求——按默认规范重新生成）"]
    lines += ["", "请依据以上材料重新生成本会话的 writeup。", "", REGEN_SPEC]

    system = (
        "你是资深 CTF writeup 撰写专家。基于给定的会话解题材料重写一份高质量、"
        "可复现的中文 writeup：结构为 题目信息/解题思路/关键步骤（可复现，每步含详细"
        "分析过程）/已排除路径/关键命令与输出/flag/复盘与可迁移技巧/完整可运行的 exp 脚本。"
        "只依据材料中的事实写作，绝不编造证据或 flag；材料不足的步骤如实标注。"
    )
    messages = [ChatMessage.system(system), ChatMessage.user("\n".join(lines))]
    try:
        response = await runtime.model.chat(messages)
    except Exception as exc:  # noqa: BLE001 - 模型失败返回可读错误
        logger.exception("WP 重新生成失败：conversation=%s", conversation_id)
        raise HTTPException(status_code=502, detail=f"WP 重新生成模型调用失败：{exc}") from exc

    markdown = (response.content or "").strip()
    if markdown.startswith("```"):
        # 防御：模型把整篇包进代码围栏时剥掉最外层
        markdown = markdown.strip("`").lstrip("markdown").lstrip("\n")
    if not markdown:
        raise HTTPException(status_code=502, detail="模型未返回 WP 内容，请重试")

    path = runtime.config.run_workspace(None, conversation_id) / "writeup.md"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown, encoding="utf-8")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"WP 写入失败：{exc}") from exc

    logger.info("WP 重新生成完成：conversation=%s chars=%d extra=%s", conversation_id, len(markdown), bool(extra))
    return {
        "conversationId": conversation_id,
        "path": str(path),
        "chars": len(markdown),
        "extraRequirements": bool(extra),
    }


__all__ = ["router"]
