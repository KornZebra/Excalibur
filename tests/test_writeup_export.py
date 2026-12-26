"""WP 导出模块测试：writeup 定位、Markdown→Word 转换与下载命名辅助。"""

from __future__ import annotations

import io
import zipfile

from ctfagent.writeup_export import (
    markdown_to_docx,
    resolve_writeup,
    writeup_preview,
    writeup_title,
)


def test_resolve_writeup_conversation_workspace(tmp_path):
    work = tmp_path / "conversations" / "conv_abc" / "work"
    work.mkdir(parents=True)
    (work / "writeup.md").write_text("# Demo", encoding="utf-8")
    conv = {"id": "conv_abc", "challengeId": None}
    assert resolve_writeup(tmp_path, conv) == work / "writeup.md"


def test_resolve_writeup_challenge_workspace(tmp_path):
    chal = tmp_path / "challenge" / "web-1"
    chal.mkdir(parents=True)
    (chal / "writeup.md").write_text("# Web", encoding="utf-8")
    conv = {"id": "conv_abc", "challengeId": "web-1"}
    assert resolve_writeup(tmp_path, conv) == chal / "writeup.md"


def test_resolve_writeup_fallback_latest(tmp_path):
    work = tmp_path / "conversations" / "conv_abc" / "work"
    work.mkdir(parents=True)
    (work / "writeup_re1.md").write_text("# RE1", encoding="utf-8")
    conv = {"id": "conv_abc"}
    assert resolve_writeup(tmp_path, conv) == work / "writeup_re1.md"


def test_resolve_writeup_missing(tmp_path):
    assert resolve_writeup(tmp_path, {"id": "conv_none"}) is None


def test_writeup_title_and_preview():
    md = "# 标题 Title\n\n正文\n"
    assert writeup_title(md) == "标题 Title"
    assert writeup_title("no heading", fallback="回退") == "回退"
    text, truncated = writeup_preview("abc")
    assert text == "abc" and truncated is False


def test_markdown_to_docx_structure():
    md = (
        "# WP 标题\n\n"
        "> 引用一行\n\n"
        "## 题目信息\n\n"
        "| 项 | 值 |\n| --- | --- |\n| 题目 | Demo |\n| 分值 | 500 |\n\n"
        "### 步骤 1\n\n"
        "- **加粗** 与 `code`\n"
        "1. 第一项\n\n"
        "```python\nprint('hi')\n```\n\n"
        "---\n\n"
        "结尾段落 [链接](https://example.com)\n"
    )
    blob = markdown_to_docx(md, title="WP 标题")
    assert blob[:2] == b"PK"
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        assert "word/document.xml" in zf.namelist()

    from docx import Document

    doc = Document(io.BytesIO(blob))
    headings = [p.text for p in doc.paragraphs if p.style.name.startswith("Heading")]
    assert "WP 标题" in headings and "题目信息" in headings
    assert len(doc.tables) == 1
    assert doc.tables[0].rows[1].cells[0].text == "题目"
    assert doc.core_properties.title == "WP 标题"
