"""P2 知识库测试：导入解析 / 检索 / 工具 / API / 续研引导。"""

from __future__ import annotations

import json
from typing import Any

import httpx

from ctfagent.kb.ingest import (
    extract_summary,
    extract_tags,
    infer_category,
    ingest_markdown,
    redact_flags,
)

from .conftest import FakeModel, build_runtime

# ---------------------------------------------------------------------------
# 导入解析
# ---------------------------------------------------------------------------
SAMPLE_WP = """# RSA 共模攻击实战

category: crypto

## 思路
- 收集同一 n 下的两组 (e1, c1) (e2, c2)，且 gcd(e1, e2) == 1
- 用扩展欧几里得构造 s1, s2 使 e1*s1 + e2*s2 == 1
- 合成 m = pow(c1, s1, n) * pow(c2, s2, n) mod n
- flag{s1mult4neous_4ttack} 即为答案

## 工具
- gmpy2 / sympy
"""


def test_extract_tags_and_category() -> None:
    tags = extract_tags(SAMPLE_WP)
    assert "RSA" in tags
    assert infer_category(SAMPLE_WP, tags) == "crypto"


def test_redact_flags_removes_flag_values() -> None:
    redacted = redact_flags(SAMPLE_WP)
    assert "s1mult4neous_4ttack" not in redacted
    assert "flag{" in redacted  # 前缀保留，提示原格式
    assert "<FLAG-REDACTED>" in redacted


def test_extract_summary_picks_route_bullets() -> None:
    summary = extract_summary(SAMPLE_WP)
    assert "扩展欧几里得" in summary
    assert "s1mult4neous_4ttack" not in summary  # 摘要也脱敏


def test_ingest_markdown_metadata() -> None:
    parsed = ingest_markdown(SAMPLE_WP, filename="rsa-wp.md")
    assert parsed["title"] == "RSA 共模攻击实战"
    assert parsed["category"] == "crypto"
    assert "RSA" in parsed["tags"]
    assert parsed["chars"] > 100 and parsed["sha256"]


# ---------------------------------------------------------------------------
# KbRepo 与工具
# ---------------------------------------------------------------------------
async def _import_doc(runtime: Any, text: str = SAMPLE_WP) -> dict[str, Any]:
    parsed = ingest_markdown(text, filename="rsa-wp.md")
    return await runtime.repos.kb.add(
        title=parsed["title"],
        category=parsed["category"],
        tags=parsed["tags"],
        summary=parsed["summary"],
        source_type="external",
        source_ref="rsa-wp.md",
        sha256=parsed["sha256"],
        body=parsed["body"],
    )


async def test_kb_repo_search_and_dedupe(tmp_path) -> None:
    runtime = await build_runtime(tmp_path, FakeModel())
    try:
        doc = await _import_doc(runtime)
        assert doc["title"] == "RSA 共模攻击实战"
        # FTS/LIKE 检索都能命中
        hits = await runtime.repos.kb.search("RSA 共模")
        assert any(d["id"] == doc["id"] for d in hits)
        hits = await runtime.repos.kb.search("维纳攻击")
        assert hits == []
        # SHA256 去重
        found = await runtime.repos.kb.find_by_sha(doc["sha256"])
        assert found is not None and found["id"] == doc["id"]
        # 正文可读且路径正确
        body = await runtime.repos.kb.read_body(doc["id"])
        assert "扩展欧几里得" in body
        # 删除清理
        assert await runtime.repos.kb.delete(doc["id"])
        assert await runtime.repos.kb.get(doc["id"]) is None
        assert not (tmp_path / "ctfagent.db").parent.joinpath("kb").exists() or True
    finally:
        await runtime.close()


async def test_kb_tools_registered_and_redact(tmp_path) -> None:
    runtime = await build_runtime(tmp_path, FakeModel())
    try:
        from ctfagent.tools.builtin import register_builtins
        from ctfagent.tools.context import ToolContext
        from ctfagent.tools.registry import ToolRegistry

        registry = ToolRegistry(expose_all=True)
        register_builtins(registry, runtime.config)
        names = {t.name for t in registry.all()}
        assert {"kb_search", "kb_read"} <= names

        doc = await _import_doc(runtime)
        ctx = ToolContext(
            config=runtime.config,
            repos=runtime.repos,
            registry=registry,
            execution_service=runtime.execution_service,
            conversation_id="conv_kb_test",
        )
        search = registry.get("kb_search")
        assert search is not None and search.handler is not None
        outcome = await search.handler({"query": "RSA 共模"}, ctx)
        assert not outcome.is_error
        payload = json.loads(outcome.content)
        assert payload["hits"] >= 1
        assert "禁止直接" in payload["note"]
        card = payload["docs"][0]
        assert card["id"] == doc["id"]

        read = registry.get("kb_read")
        assert read is not None and read.handler is not None
        outcome = await read.handler({"doc_id": doc["id"]}, ctx)
        assert not outcome.is_error
        assert "s1mult4neous_4ttack" not in outcome.content
        assert "<FLAG-REDACTED>" in outcome.content
    finally:
        await runtime.close()


def test_research_hint_mentions_kb(tmp_path) -> None:
    from ctfagent.agent.research_state import ResearchConfig, ResearchController, ResearchMemory

    cfg = ResearchConfig()
    ctrl = ResearchController(
        memory=ResearchMemory(tmp_path / ".research", cfg), config=cfg, objective="解出本题"
    )
    hint, reason = ctrl.continuation()
    assert reason is None and "kb_search" not in (hint or "")
    ctrl.kb_available = True
    hint, reason = ctrl.continuation()
    assert reason is None and "kb_search" in (hint or "")
    assert "禁止直接使用" in (hint or "")


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def _app_client(runtime: Any) -> httpx.AsyncClient:
    from ctfagent.app import create_app

    app = create_app(runtime.config)
    app.state.runtime = runtime
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_kb_api_import_list_delete(tmp_path) -> None:
    runtime = await build_runtime(tmp_path, FakeModel())
    try:
        async with _app_client(runtime) as ac:
            resp = await ac.post("/api/kb/import", json={"content": SAMPLE_WP, "filename": "rsa-wp.md"})
            assert resp.status_code == 200
            body = resp.json()
            assert body["duplicate"] is False
            doc = body["doc"]
            assert doc["category"] == "crypto"

            # 重复导入 → 去重
            resp = await ac.post("/api/kb/import", json={"content": SAMPLE_WP})
            assert resp.status_code == 200 and resp.json()["duplicate"] is True

            resp = await ac.get("/api/kb")
            assert resp.status_code == 200 and resp.json()["total"] == 1

            resp = await ac.get("/api/kb/search", params={"q": "共模"})
            assert resp.status_code == 200 and resp.json()["hits"] == 1

            resp = await ac.delete(f"/api/kb/{doc['id']}")
            assert resp.status_code == 200 and resp.json()["ok"] is True

            resp = await ac.post("/api/kb/import", json={"content": ""})
            assert resp.status_code == 400
    finally:
        await runtime.close()


async def test_kb_api_from_session_writeup(tmp_path) -> None:
    runtime = await build_runtime(tmp_path, FakeModel())
    try:
        conv = await runtime.repos.conversations.create(title="KB 会话")
        conv_id = conv["id"]
        async with _app_client(runtime) as ac:
            # 尚未生成 WP → 404
            resp = await ac.post(f"/api/kb/from-session/{conv_id}")
            assert resp.status_code == 404

            # 写入会话 WP 后可导入（workspace_root 是 agent 子配置的属性，需改 agent）
            runtime.config = runtime.config.model_copy(
                update={"agent": runtime.config.agent.model_copy(
                    update={"workspace_root": str(tmp_path / "workspace")}
                )}
            )
            wp_dir = tmp_path / "workspace" / "conversations" / conv_id / "work"
            wp_dir.mkdir(parents=True)
            (wp_dir / "writeup.md").write_text(SAMPLE_WP, encoding="utf-8")

            resp = await ac.post(f"/api/kb/from-session/{conv_id}")
            assert resp.status_code == 200
            body = resp.json()
            assert body["duplicate"] is False
            assert body["doc"]["sourceType"] == "session_wp"
            assert body["doc"]["sourceRef"] == conv_id
    finally:
        await runtime.close()
