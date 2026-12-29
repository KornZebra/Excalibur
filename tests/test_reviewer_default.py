"""默认审查模式与审查选项纯文本回归测试。"""

from __future__ import annotations

import re
from pathlib import Path

from ctfagent.config import HITLConfig

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB = REPO_ROOT / "web"


def test_default_reviewer_is_full_access() -> None:
    assert HITLConfig().default_reviewer == "none"
    example = (REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8")
    assert re.search(r"^  default_reviewer:\s*none\b", example, re.MULTILINE)


def test_reviewer_options_have_no_emoji() -> None:
    html = (WEB / "index.html").read_text(encoding="utf-8")
    hitl = (WEB / "js" / "hitl.js").read_text(encoding="utf-8")
    assert '>人工审查</button>' in html
    assert '>AI 快速审查</button>' in html
    assert '>完全访问</button>' in html
    assert ">命令不经审查</span>" in html
    assert "human: '人工审查'" in hitl
    assert "audit_agent: 'AI 快速审查'" in hitl
    assert "none: '完全访问'" in hitl
    # 审查模式选项与标签不携带表情图案
    for emoji in ("🧑", "🤖", "⚡", "✓"):
        assert emoji not in html.split('id="reviewer-switch"')[1].split('</div>')[0]
        assert emoji not in hitl.split("var REVIEWER_LABELS = {")[1].split("};")[0]
