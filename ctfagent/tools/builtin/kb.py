"""知识库参考工具：kb_search / kb_read（P2 知识库设计）。

安全边界（评审结论）：
- 摘要卡与正文分页返回前一律抹除 flag 形态内容——参考 WP 中的 flag 属于**其他题目**，
  绝不能成为本题答案来源；
- 完成门（research_status completed）仍只认本次运行的工具证据，KB 内容只能作为
  ``kind=reference`` 的研究账本条目。
"""

from __future__ import annotations

import json
from typing import Any

from ...kb.ingest import redact_flags
from ...models.types import ToolOutcome
from ..guard import soft_failure

#: 单次读取返回的最大字符数（正文分页，避免整篇注入挤占研究预算）
KB_READ_CHUNK = 6000

_SEARCH_NOTE = (
    "注意：以下为知识库中同类题型的 writeup 参考。"
    "参考 WP 中的 flag 属于其他题目，禁止直接作为本题答案；只参考思路与方法。"
    "命中内容可用 research_record(kind=reference) 记入研究账本并标注来源。"
)


def _str(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


def build_kb_tools() -> list[Any]:
    from ..registry import ToolDefinition

    async def kb_search(args: dict[str, Any], ctx: Any) -> ToolOutcome:
        query = str(args.get("query") or args.get("q") or "").strip()
        if not query:
            return ToolOutcome.error(
                soft_failure(
                    "缺少 query 参数。",
                    tool="kb_search",
                    hint="用题目关键词/技术名词检索，如 'padding oracle'、'RSA 共模'。",
                )
            )
        category = str(args.get("category") or "").strip()
        tag = str(args.get("tag") or "").strip()
        try:
            limit = max(1, min(int(args.get("limit") or 5), 10))
        except (TypeError, ValueError):
            limit = 5
        repo = ctx.repos.kb
        docs = await repo.search(query, limit=limit, category=category, tag=tag)
        if not docs:
            return ToolOutcome.ok(
                "知识库中没有命中相关 writeup。可换更泛的技术关键词（如 'RSA'、'栈溢出'）重试，"
                "或由管理员导入同类题型的优质 WP。"
            )
        cards = []
        for doc in docs:
            await repo.bump_hits(doc["id"])
            cards.append(
                {
                    "id": doc["id"],
                    "title": doc["title"],
                    "category": doc["category"],
                    "tags": doc["tags"],
                    "summary": doc["summary"],
                    "chars": doc["chars"],
                }
            )
        payload = {"note": _SEARCH_NOTE, "hits": len(cards), "docs": cards}
        return ToolOutcome.ok(json.dumps(payload, ensure_ascii=False))

    async def kb_read(args: dict[str, Any], ctx: Any) -> ToolOutcome:
        doc_id = str(args.get("doc_id") or args.get("id") or "").strip()
        if not doc_id:
            return ToolOutcome.error(
                soft_failure("缺少 doc_id 参数。", tool="kb_read", hint="先 kb_search 拿到文档 id。")
            )
        repo = ctx.repos.kb
        doc = await repo.get(doc_id)
        if doc is None:
            return ToolOutcome.error(
                soft_failure(f"知识库文档不存在：{doc_id}", tool="kb_read", hint="用 kb_search 重新检索。")
            )
        try:
            offset = max(0, int(args.get("offset") or 0))
            max_chars = max(200, min(int(args.get("max_chars") or KB_READ_CHUNK), 20000))
        except (TypeError, ValueError):
            offset, max_chars = 0, KB_READ_CHUNK
        try:
            body = await repo.read_body(doc_id)
        except OSError as exc:
            return ToolOutcome.error(soft_failure(f"正文读取失败：{exc}", tool="kb_read"))
        await repo.bump_hits(doc_id)
        clean = redact_flags(body)
        chunk = clean[offset : offset + max_chars]
        header = (
            f"[KB:{doc_id}] {doc['title']}（{doc['category']}，标签 {'/'.join(doc['tags']) or '无'}，"
            f"共 {len(clean)} 字符，本次显示 {offset}-{offset + len(chunk)}）\n"
            f"{_SEARCH_NOTE}\n\n"
        )
        next_offset = offset + len(chunk)
        if next_offset < len(clean):
            header += f"\n（未完，续读请带 offset={next_offset}）"
        return ToolOutcome.ok(header + chunk)

    return [
        ToolDefinition(
            name="kb_search",
            short_description="检索知识库中同类题型的 writeup 参考",
            description=(
                "按关键词/技术标签检索知识库（人工导入的优质 WP）。"
                "卡点多轮无进展时使用；返回摘要卡（标题/标签/路线骨架），"
                "正文用 kb_read 分页获取。注意：参考 WP 中的 flag 属于其他题目，禁止直接使用。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": _str("检索词（技术名词/题面关键词），如 'padding oracle'、'RSA 共模'"),
                    "category": _str("限定分类（crypto/web/pwn/reverse/misc）"),
                    "tag": _str("限定技术标签（如 padding-oracle、ROP）"),
                },
                "required": ["query"],
            },
            handler=kb_search,
            source="builtin",
            category="research",
            always_expose=True,
        ),
        ToolDefinition(
            name="kb_read",
            short_description="分页读取知识库 writeup 正文（自动抹除 flag）",
            description="按 kb_search 返回的文档 id 读取正文片段；返回内容已抹除 flag 形态信息。",
            parameters={
                "type": "object",
                "properties": {
                    "doc_id": _str("kb_search 返回的文档 id"),
                    "offset": {"type": "integer", "description": "起始字符偏移（续读用）"},
                    "max_chars": {"type": "integer", "description": "本次最多返回字符数（默认 6000）"},
                },
                "required": ["doc_id"],
            },
            handler=kb_read,
            source="builtin",
            category="research",
            always_expose=True,
        ),
    ]


__all__ = ["build_kb_tools"]
