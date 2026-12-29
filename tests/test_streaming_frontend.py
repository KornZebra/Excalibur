"""前端流式渲染静态接线断言（无 Node 构建链，按项目惯例做静态检查）。

覆盖 2026-12-28 修复的流式闪烁/跳动/错位问题：
1. 贴底跟随不再依赖 CSS `scroll-behavior: smooth`，改由 rAF 缓动 + ResizeObserver 驱动；
2. 每轮模型输出各自成块（`beginResponse` 不再复用上一轮正文块）；
3. 正文流式 Markdown 采用「稳定前缀一次性渲染 + 尾部增量重绘」；
4. 思考文本增量追加 + 思考框内部滚动跟随；
5. 规划块与已流式渲染的正文去重，不重复占位/原地改写。
"""

from __future__ import annotations

import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web"


def read(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


def _css_block(css: str, selector: str) -> str:
    match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert match, f"CSS 缺少 {selector} 规则"
    return match.group(1)


def test_timeline_has_no_css_smooth_scroll():
    """`.timeline` 不能有 scroll-behavior: smooth（会让流式贴底跟随滞后/误判用户上滚）。"""
    block = _css_block(read("css/style.css"), ".timeline")
    # 注释里可以提到该关键字，但规则本体不能出现声明
    body = re.sub(r"/\*.*?\*/", "", block, flags=re.S)
    assert "scroll-behavior" not in body


def test_timeline_js_uses_rAF_follow_and_resize_observer():
    timeline = read("js/timeline.js")
    assert "ResizeObserver" in timeline
    assert "function scheduleFollow" in timeline
    assert "function followTick" in timeline
    assert "FOLLOW_MAX_STEP" in timeline and "FOLLOW_EASE" in timeline
    # 程序写入的滚动不应被误判为用户上滚
    assert "view.autoTop" in timeline
    # 用户滚轮向上立即解除贴底
    assert "function onWheel" in timeline
    # 旧的 userScrolledUp 状态已移除
    assert "userScrolledUp" not in timeline


def test_timeline_js_each_round_gets_its_own_response_box():
    timeline = read("js/timeline.js")
    assert "function newResponseBox" in timeline
    begin = timeline[timeline.index("function beginResponse"):]
    begin = begin[: begin.index("function appendResponse")]
    # 新一轮回复关闭旧目标（首个 delta 再新建块），不再复用已连接的旧块
    assert "view.response = null" in begin
    assert "isConnected" not in begin


def test_timeline_js_streaming_markdown_is_incremental():
    timeline = read("js/timeline.js")
    markdown = read("js/markdown.js")
    assert "function stableLength" in markdown
    assert "stableLength: stableLength" in markdown
    assert "function makeStreamMdTarget" in timeline
    assert "function applyStreamMd" in timeline
    assert "md-stable" in timeline and "md-tail" in timeline
    # 增量渲染：稳定前缀 append，而不是每帧整段 innerHTML
    assert "insertAdjacentHTML('beforeend'" in timeline


def test_timeline_js_thinking_text_appends_incrementally():
    timeline = read("js/timeline.js")
    assert "createTextNode" in timeline
    assert "function followInnerScroll" in timeline
    assert "innerPinned" in timeline


def test_timeline_js_dedupes_planning_block():
    timeline = read("js/timeline.js")
    planning = timeline[timeline.index("function appendPlanning"):]
    planning = planning[: planning.index("function newResponseBox")]
    # 本轮正文已流式渲染同样内容时，不再创建/覆盖「规划」块
    assert "view.response.buf" in planning
    assert "return;" in planning


def test_css_has_stream_markdown_wrappers():
    css = read("css/style.css")
    assert ".md-stable" in css and ".md-tail" in css
    assert ".md > .md-stable > *:first-child" in css


def test_min_js_finalize_preserves_view():
    min_js = read("js/min.js")
    assert "preserveView: true" in min_js
    # 收尾不再无条件把滚动条拉到底部
    assert "refs.stream.scrollTop = refs.stream.scrollHeight" not in min_js


def test_render_history_shows_reasoning():
    """历史消息携带 reasoning 时渲染可展开思考块，与导出内容一致。"""
    timeline = read("js/timeline.js")
    assert "function makeHistoryThinking" in timeline
    history = timeline[timeline.index("function renderHistory"):]
    assert "makeHistoryThinking(reasoning)" in history
    assert "msg.reasoning" in history
