"""v16：知识库默认开启 + bootstrap 预注入。

验收：
1. `knowledge.enabled` 默认 True（开箱即用，不再需要手工改配置）；
2. 索引标题取"人能读的一级标题"，而不是清一色的 `SKILL`；
3. 检索按题目关键词命中正确的方法论文档；
4. bootstrap 预注入带"不是本题事实"的免责措辞，explore 不注入，开关可关；
5. `search_knowledge_base` 工具在启用时可用、语料为空时给出可操作提示。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ctfagent.config import AppConfig
from ctfagent.knowledge.indexer import extract_title
from ctfagent.knowledge.retriever import register_knowledge_tools
from ctfagent.orchestrator.dispatcher import Dispatcher
from ctfagent.orchestrator.policy import ChallengeSnapshot
from ctfagent.tools.registry import ToolRegistry

pytestmark = pytest.mark.asyncio

WEB_DOC = """---
name: web-demo
description: demo
---

# Web 分诊演示

## 一、入口地图

先确认技术栈与入口点，再谈漏洞。目录枚举只做到能看结构为止。
"""

PWN_DOC = """# 二进制题演示

先看保护机制，再定位崩溃点与偏移。栈溢出需要先确认可控性。
"""


def _corpus(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "skills" / "web-demo").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "pwn-demo").mkdir(parents=True, exist_ok=True)
    (root / "skills" / "web-demo" / "SKILL.md").write_text(WEB_DOC, encoding="utf-8")
    (root / "skills" / "pwn-demo" / "SKILL.md").write_text(PWN_DOC, encoding="utf-8")
    return root


def _config(root: Path, *, enabled: bool = True, inject: bool = True) -> AppConfig:
    base = AppConfig(project_root=root, db_path=str(root / "t.db"))
    return base.model_copy(
        update={
            "knowledge": base.knowledge.model_copy(
                update={
                    "enabled": enabled,
                    "bootstrap_inject": inject,
                    "index_path": str(root / "k.jsonl"),
                    "corpus_dir": "skills",
                }
            )
        }
    )


class _FakePool:
    def __init__(self) -> None:
        self.specs: list[Any] = []

    def active(self) -> list[Any]:
        return []

    def has_capacity(self) -> bool:
        return True

    def stats(self) -> dict[str, int]:
        return {"active": 0}

    def start(self, spec: Any) -> None:
        self.specs.append(spec)

    def attach_wake(self, event: Any) -> None:
        return None


# ----------------------------------------------------------------------
# 1. 默认开启
# ----------------------------------------------------------------------
async def test_knowledge_enabled_by_default() -> None:
    config = AppConfig()
    assert config.knowledge.enabled is True
    assert config.knowledge.bootstrap_inject is True


# ----------------------------------------------------------------------
# 2. 标题提取
# ----------------------------------------------------------------------
async def test_extract_title_prefers_h1() -> None:
    assert extract_title(WEB_DOC, "SKILL") == "Web 分诊演示"
    assert extract_title(PWN_DOC, "SKILL") == "二进制题演示"


async def test_extract_title_falls_back_to_frontmatter_then_stem() -> None:
    no_h1 = "---\nname: fallback-name\n---\n\n正文没有一级标题\n"
    assert extract_title(no_h1, "SKILL") == "fallback-name"
    assert extract_title("完全没有结构", "SKILL") == "SKILL"


# ----------------------------------------------------------------------
# 3. 检索
# ----------------------------------------------------------------------
async def test_index_and_search(tmp_path: Path) -> None:
    from ctfagent.knowledge.retriever import get_index

    config = _config(_corpus(tmp_path))
    index = get_index(config, rebuild=True)
    assert len(index) > 0

    hits = index.search("栈溢出 偏移", top_k=1)
    assert hits and "二进制" in hits[0]["title"]

    hits = index.search("目录枚举 技术栈", top_k=1)
    assert hits and "Web 分诊演示" == hits[0]["title"]


# ----------------------------------------------------------------------
# 4. bootstrap 预注入
# ----------------------------------------------------------------------
async def test_bootstrap_block_injects_with_disclaimer(tmp_path: Path) -> None:
    config = _config(_corpus(tmp_path))
    dispatcher = Dispatcher(config=config, repos=None, pool=_FakePool(), interval_seconds=0.05)  # type: ignore[arg-type]
    challenge = {"name": "栈溢出 pwn", "category": "pwn", "description": "定位偏移后 ROP"}

    block = await dispatcher._knowledge_block(challenge)
    assert block, "应命中 pwn 方法论"
    assert "不是本题事实" in block
    assert "二进制" in block


async def test_bootstrap_block_respects_switches(tmp_path: Path) -> None:
    root = _corpus(tmp_path)
    challenge = {"name": "栈溢出", "category": "pwn", "description": "ROP"}

    off = Dispatcher(config=_config(root, enabled=False), repos=None, pool=_FakePool(), interval_seconds=0.05)  # type: ignore[arg-type]
    assert await off._knowledge_block(challenge) == ""

    no_inject = Dispatcher(config=_config(root, inject=False), repos=None, pool=_FakePool(), interval_seconds=0.05)  # type: ignore[arg-type]
    assert await no_inject._knowledge_block(challenge) == ""


async def test_bootstrap_block_empty_when_nothing_matches(tmp_path: Path) -> None:
    config = _config(_corpus(tmp_path))
    dispatcher = Dispatcher(config=config, repos=None, pool=_FakePool(), interval_seconds=0.05)  # type: ignore[arg-type]
    assert await dispatcher._knowledge_block({"name": "zzz", "description": "qqq"}) == ""
    assert await dispatcher._knowledge_block(None) == ""


async def test_only_bootstrap_gets_knowledge_block(tmp_path: Path) -> None:
    """explore 注入方法论会干扰执行焦点：它只该出现在开局。"""
    config = _config(_corpus(tmp_path))
    dispatcher = Dispatcher(config=config, repos=None, pool=_FakePool(), interval_seconds=0.05)  # type: ignore[arg-type]
    dispatcher.repos = type("R", (), {"challenges": type("C", (), {"get": staticmethod(lambda _cid: _none())})()})()  # type: ignore[assignment]
    dispatcher._worker_setup = lambda challenge: ("prompt", ["read_file"], "worker")  # type: ignore[assignment]

    await dispatcher._spawn(
        ChallengeSnapshot(challenge_id="chal_kb"),
        task_type="bootstrap",
        idea=None,
    )
    await dispatcher._spawn(
        ChallengeSnapshot(challenge_id="chal_kb"),
        task_type="explore",
        idea={"id": "i1", "text": "定位偏移"},
    )
    bootstrap_spec, explore_spec = dispatcher.pool.specs  # type: ignore[attr-defined]
    # 语料里没有 "chal_kb" 相关词，所以这里主要验证"不报错且不误注入"
    assert "本地方法论命中" not in explore_spec.handoff


async def _none():
    return None


# ----------------------------------------------------------------------
# 5. 工具可用性
# ----------------------------------------------------------------------
async def test_search_tool_available_and_reports_empty_corpus(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    config = _config(root)
    registry = ToolRegistry()
    register_knowledge_tools(registry, config)
    tool = registry.get("search_knowledge_base")
    assert tool is not None

    from ctfagent.tools.context import ToolContext

    ctx = ToolContext(
        config=config,
        repos=None,  # type: ignore[arg-type]
        registry=registry,
        execution_service=None,  # type: ignore[arg-type]
        conversation_id="c1",
    )
    outcome = await tool.handler({"query": "栈溢出"}, ctx)
    assert outcome.is_error
    assert "知识库为空" in outcome.content or "没有可检索" in outcome.content
