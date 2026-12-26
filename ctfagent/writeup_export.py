"""WP（writeup）导出：定位会话对应的 writeup.md，并提供 Markdown → Word(.docx) 转换。

定位规则与 ``report_generate`` 落盘路径保持一致（见 ``AppConfig.run_workspace``）：

- 会话绑定题目：``workspace/challenge/<challenge_id>/writeup.md``；
- 会话未绑定题目：``workspace/conversations/<conversation_id>/work/writeup.md``；
- 若标准文件不存在，回退到同目录下最新的 ``writeup*.md``（兼容手工命名的 WP）。

Word 导出仅依赖 ``python-docx``，不调用 LLM、不联网，纯本地转换。
"""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

_SAFE_SEG_RE = re.compile(r"[^A-Za-z0-9_.\-]")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^([-*_])(\s*\1){2,}\s*$")
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_NUMBERED_RE = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_INLINE_RE = re.compile(r"(\*\*.+?\*\*|`[^`\n]+`|\[[^\]\n]+\]\([^)\n]+\))")
_CJK_RE = re.compile(r"[\u3000-\u9fff\uff00-\uffef]")

_PREVIEW_LIMIT = 30000


def _safe_segment(value: str) -> str:
    return _SAFE_SEG_RE.sub("_", (value or "").strip() or "_anon")


def writeup_dirs(workspace_root: Path, conversation: dict[str, Any]) -> list[Path]:
    """按优先级返回该会话可能存放 WP 的目录（纯路径计算，不创建目录）。"""
    dirs: list[Path] = []
    challenge_id = str(conversation.get("challengeId") or conversation.get("challenge_id") or "").strip()
    if challenge_id:
        dirs.append(workspace_root / "challenge" / _safe_segment(challenge_id))
    conversation_id = str(conversation.get("id") or "")
    dirs.append(workspace_root / "conversations" / _safe_segment(conversation_id) / "work")
    return dirs


def resolve_writeup(workspace_root: Path, conversation: dict[str, Any]) -> Path | None:
    """定位会话的 WP 文件；不存在返回 ``None``。"""
    dirs = writeup_dirs(workspace_root, conversation)
    for directory in dirs:
        primary = directory / "writeup.md"
        if primary.is_file():
            return primary
    candidates: list[Path] = []
    for directory in dirs:
        if directory.is_dir():
            candidates.extend(p for p in directory.glob("writeup*.md") if p.is_file())
    if candidates:
        return max(candidates, key=lambda p: p.stat().st_mtime)
    return None


def writeup_title(markdown: str, *, fallback: str = "CTF Writeup") -> str:
    """取正文首个一级标题作为 WP 标题，缺省回退到会话标题。"""
    for line in (markdown or "").splitlines():
        match = _HEADING_RE.match(line.strip())
        if match and len(match.group(1)) == 1:
            return _plain_inline(match.group(2))
    return fallback or "CTF Writeup"


def writeup_preview(markdown: str) -> tuple[str, bool]:
    """返回（预览文本, 是否截断）。"""
    text = markdown or ""
    if len(text) <= _PREVIEW_LIMIT:
        return text, False
    return text[:_PREVIEW_LIMIT], True


# ---------------------------------------------------------------------------
# Markdown → Word(.docx)
# ---------------------------------------------------------------------------
def _plain_inline(text: str) -> str:
    """去掉行内 Markdown 标记，得到纯文本（标题/表格单元格用）。"""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    text = re.sub(r"\[([^\]\n]+)\]\(([^)\n]+)\)", lambda m: m.group(1), text)
    return text.strip()


def _split_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _join_paragraph(lines: list[str]) -> str:
    """合并段落内的软换行：中文行之间直接拼接，其余用空格连接。"""
    out = ""
    for line in lines:
        if not out:
            out = line
        elif _CJK_RE.search(out[-1]) or _CJK_RE.search(line[0]):
            out += line
        else:
            out += " " + line
    return out


def _set_east_asia(style_or_run: Any, font_name: str) -> None:
    from docx.oxml.ns import qn

    element = style_or_run.element if hasattr(style_or_run, "element") else style_or_run._element
    rpr = element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = rpr.makeelement(qn("w:rFonts"), {})
        rpr.append(rfonts)
    rfonts.set(qn("w:eastAsia"), font_name)


def _shade(paragraph: Any, fill: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    ppr = paragraph._p.get_or_add_pPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    ppr.append(shd)


def markdown_to_docx(markdown: str, *, title: str | None = None) -> bytes:
    """把 Markdown 渲染为排版良好的 Word 文档，返回 ``.docx`` 字节流。"""
    try:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH  # noqa: F401
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Pt, RGBColor
    except ImportError as exc:  # pragma: no cover - 镜像构建时已安装 python-docx
        raise RuntimeError("缺少 python-docx 依赖，无法导出 Word 文档") from exc

    doc = Document()
    body_font = "Microsoft YaHei"
    code_font = "Consolas"

    normal = doc.styles["Normal"]
    normal.font.name = body_font
    normal.font.size = Pt(10.5)
    _set_east_asia(normal, body_font)

    heading_color = RGBColor(0x1B, 0x2A, 0x3A)
    for style_name in ("Heading 1", "Heading 2", "Heading 3", "Heading 4", "Heading 5", "Heading 6"):
        try:
            style = doc.styles[style_name]
        except KeyError:
            continue
        style.font.name = body_font
        style.font.color.rgb = heading_color
        _set_east_asia(style, body_font)

    def add_inline(paragraph: Any, text: str, *, base_bold: bool = False) -> None:
        pos = 0
        for match in _INLINE_RE.finditer(text):
            if match.start() > pos:
                run = paragraph.add_run(text[pos : match.start()])
                if base_bold:
                    run.bold = True
            token = match.group(0)
            if token.startswith("**") and token.endswith("**") and len(token) > 4:
                run = paragraph.add_run(token[2:-2])
                run.bold = True
            elif token.startswith("`") and token.endswith("`"):
                run = paragraph.add_run(token[1:-1])
                run.font.name = code_font
                run.font.size = Pt(9.5)
                run.font.color.rgb = RGBColor(0x9C, 0x2F, 0x2F)
            else:
                link = re.match(r"\[([^\]\n]+)\]\(([^)\n]+)\)", token)
                label, url = (link.group(1), link.group(2)) if link else (token, "")
                run = paragraph.add_run(label)
                if base_bold:
                    run.bold = True
                if url and url != label:
                    tail = paragraph.add_run(f" ({url})")
                    tail.font.color.rgb = RGBColor(0x55, 0x66, 0x77)
                    tail.font.size = Pt(9)
            pos = match.end()
        if pos < len(text):
            run = paragraph.add_run(text[pos:])
            if base_bold:
                run.bold = True

    def add_paragraph(text: str, *, style_name: str | None = None) -> Any:
        paragraph = doc.add_paragraph(style=style_name) if style_name else doc.add_paragraph()
        add_inline(paragraph, text)
        return paragraph

    def add_heading(text: str, level: int) -> None:
        paragraph = doc.add_heading("", level=min(level, 4))
        add_inline(paragraph, text)

    def add_code(lines: list[str]) -> None:
        paragraph = doc.add_paragraph()
        paragraph.paragraph_format.space_before = Pt(3)
        paragraph.paragraph_format.space_after = Pt(6)
        paragraph.paragraph_format.left_indent = Pt(6)
        _shade(paragraph, "F3F5F7")
        if not lines:
            lines = [""]
        for index, line in enumerate(lines):
            run = paragraph.add_run(line)
            run.font.name = code_font
            run.font.size = Pt(9)
            _set_east_asia(run, code_font)
            if index < len(lines) - 1:
                run.add_break()

    def add_list_item(text: str, *, ordered: bool, indent: int) -> None:
        depth = 1 + min(indent // 2, 2)
        candidates = (
            ["List Number", "List Number 2", "List Number 3"]
            if ordered
            else ["List Bullet", "List Bullet 2", "List Bullet 3"]
        )
        style_name = candidates[depth - 1]
        try:
            paragraph = doc.add_paragraph(style=style_name)
        except KeyError:
            paragraph = doc.add_paragraph()
            paragraph.paragraph_format.left_indent = Pt(18 * depth)
            text = ("• " if not ordered else "") + text
        add_inline(paragraph, text)

    def add_quote(lines: list[str]) -> None:
        try:
            paragraph = doc.add_paragraph(style="Quote")
        except KeyError:
            paragraph = doc.add_paragraph()
            paragraph.paragraph_format.left_indent = Pt(14)
        paragraph.paragraph_format.left_indent = Pt(14)
        run_count = len(paragraph.runs)
        add_inline(paragraph, _join_paragraph(lines))
        for run in paragraph.runs[run_count:]:
            run.italic = True
            run.font.color.rgb = RGBColor(0x5A, 0x66, 0x74)

    def add_hr() -> None:
        paragraph = doc.add_paragraph()
        ppr = paragraph._p.get_or_add_pPr()
        borders = OxmlElement("w:pBdr")
        bottom = OxmlElement("w:bottom")
        bottom.set(qn("w:val"), "single")
        bottom.set(qn("w:sz"), "6")
        bottom.set(qn("w:space"), "1")
        bottom.set(qn("w:color"), "C4CAD3")
        borders.append(bottom)
        ppr.append(borders)

    def add_table(header: list[str], rows: list[list[str]]) -> None:
        columns = max([len(header)] + [len(r) for r in rows])
        if columns <= 0:
            return
        table = doc.add_table(rows=1, cols=columns)
        try:
            table.style = "Table Grid"
        except (KeyError, ValueError):
            pass
        for index in range(columns):
            cell = table.rows[0].cells[index]
            cell.text = ""
            paragraph = cell.paragraphs[0]
            add_inline(paragraph, header[index] if index < len(header) else "", base_bold=True)
        for row in rows:
            cells = table.add_row().cells
            for index in range(columns):
                cells[index].text = ""
                paragraph = cells[index].paragraphs[0]
                add_inline(paragraph, row[index] if index < len(row) else "")
        doc.add_paragraph()

    lines = (markdown or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    index = 0
    total = len(lines)
    while index < total:
        raw = lines[index]
        stripped = raw.strip()

        if stripped.startswith("```"):
            index += 1
            code_lines: list[str] = []
            while index < total and not lines[index].strip().startswith("```"):
                code_lines.append(lines[index])
                index += 1
            index += 1  # 跳过闭合围栏
            add_code(code_lines)
            continue

        if stripped.startswith("|") and index + 1 < total and _TABLE_SEP_RE.match(lines[index + 1]):
            header = _split_row(stripped)
            index += 2
            rows: list[list[str]] = []
            while index < total and lines[index].strip().startswith("|"):
                rows.append(_split_row(lines[index]))
                index += 1
            add_table(header, rows)
            continue

        heading = _HEADING_RE.match(stripped)
        if heading:
            add_heading(_plain_inline(heading.group(2)), len(heading.group(1)))
            index += 1
            continue

        if _HR_RE.match(stripped):
            add_hr()
            index += 1
            continue

        if stripped.startswith(">"):
            quote_lines: list[str] = []
            while index < total and lines[index].strip().startswith(">"):
                quote_lines.append(re.sub(r"^>\s?", "", lines[index].strip()))
                index += 1
            add_quote(quote_lines)
            continue

        bullet = _BULLET_RE.match(raw)
        if bullet:
            add_list_item(bullet.group(2).strip(), ordered=False, indent=len(bullet.group(1)))
            index += 1
            continue

        numbered = _NUMBERED_RE.match(raw)
        if numbered:
            add_list_item(numbered.group(3).strip(), ordered=True, indent=len(numbered.group(1)))
            index += 1
            continue

        if not stripped:
            index += 1
            continue

        paragraph_lines = [stripped]
        index += 1
        while index < total:
            nxt = lines[index]
            nxt_stripped = nxt.strip()
            if (
                not nxt_stripped
                or nxt_stripped.startswith(("```", "|", ">", "#"))
                or _HR_RE.match(nxt_stripped)
                or _BULLET_RE.match(nxt)
                or _NUMBERED_RE.match(nxt)
            ):
                break
            paragraph_lines.append(nxt_stripped)
            index += 1
        add_paragraph(_join_paragraph(paragraph_lines))

    if title:
        doc.core_properties.title = title

    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


__all__ = [
    "markdown_to_docx",
    "resolve_writeup",
    "writeup_dirs",
    "writeup_preview",
    "writeup_title",
]
