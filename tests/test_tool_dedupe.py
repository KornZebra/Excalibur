"""工具清单去重闸门测试：防止同名工具在 schemas 数组中出现两次。

背景：注册表是进程级长寿对象，研究工具（research_status/record/recall）每轮
运行重新注册同名新定义。若组装「可见工具 + 新研究工具」直接拼接，第二轮运行起
schemas 数组会含重复工具名——OpenAI/DeepSeek 容忍，Kimi 等严格网关 503
（code 11152 "the tool name is invalid or duplicated"）。
"""

from __future__ import annotations

from typing import Any

from ctfagent.agent.loop import dedupe_tools_by_name
from ctfagent.tools.registry import ToolDefinition, ToolRegistry


def _tool(name: str, version: int) -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description=f"{name} v{version}",
        parameters={"type": "object", "properties": {}},
        handler=lambda args, ctx=None: None,  # type: ignore[arg-type,return-value]
        source="builtin",
        category="research",
        always_expose=True,
    )


def _research_tools(version: int) -> list[ToolDefinition]:
    return [_tool(n, version) for n in ("research_status", "research_record", "research_recall")]


def _schema_names(schemas: list[dict[str, Any]]) -> list[str]:
    return [s["function"]["name"] for s in schemas]


def test_research_tools_unique_across_two_runs() -> None:
    """复刻 loop 组装序列：第二轮起可见工具已含同名旧定义，不得重复。"""
    registry = ToolRegistry(expose_all=True)
    registry.register(_tool("blackboard_get", 0))
    registry.register(_tool("memory_write", 0))

    for run in (1, 2, 3):
        fresh = _research_tools(run)
        registry.register_many(fresh)
        tools = registry.visible_tools()  # 第二轮起已包含上轮同名旧定义
        stale = {t.name for t in fresh}
        tools = [t for t in tools if t.name not in stale] + fresh
        schemas = [t.openai_schema() for t in dedupe_tools_by_name(tools)]

        names = _schema_names(schemas)
        assert len(names) == len(set(names)), f"第 {run} 轮 schemas 出现重复工具名"
        assert len(names) == 5  # 2 基础 + 3 研究工具
        # 必须是本次运行的新定义（描述带版本号），不是注册表里的陈旧闭包
        for tool_name in ("research_status", "research_record", "research_recall"):
            match = [s for s in schemas if s["function"]["name"] == tool_name]
            assert match[0]["function"]["description"].endswith(f"v{run}")


def test_dedupe_preserves_order_and_first_wins() -> None:
    a = _tool("alpha", 1)
    a_dup = _tool("alpha", 2)
    b = _tool("beta", 1)
    out = dedupe_tools_by_name([a, b, a_dup])
    assert [t.name for t in out] == ["alpha", "beta"]
    assert out[0] is a


def test_registry_dict_semantics_reject_nothing() -> None:
    """注册表本身按名覆盖（后者胜）；重复防线在组装层 schemas 闸门。"""
    registry = ToolRegistry(expose_all=True)
    registry.register(_tool("x_tool", 1))
    registry.register(_tool("x_tool", 2))
    assert len(registry.names()) == 1
    assert registry.get("x_tool").description.endswith("v2")  # type: ignore[union-attr]
