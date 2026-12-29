"""知识库（KB）：外源优质 writeup 的导入解析与检索支撑。

定位（与既有记忆系统区分）：
- **Lessons**：解题过程自产的「一题一课」短条目；
- **blackboard / .research**：单题过程态与证据链（会话隔离）；
- **KB**：跨题目、跨会话的**全局外源参考库**（人工导入的优质 md WP）。

安全边界（评审结论，务必维持）：
1. WP 正文中的 flag 形态内容在**摘要卡与工具返回**里一律抹除——模型看到的
   参考 WP 绝不能携带可被误用的他题 flag；
2. KB 命中只能以 ``kind=reference`` 进研究账本，``research_status(completed)``
   完成门仍然只认本次运行的工具证据。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from ..constants import DEFAULT_FLAG_PATTERN

__all__ = [
    "extract_summary",
    "extract_tags",
    "infer_category",
    "ingest_markdown",
    "redact_flags",
]

#: flag 形态内容抹除：保留前缀（提示原格式），抹掉值本体
_FLAG_RE = re.compile(DEFAULT_FLAG_PATTERN)

#: 技术标签词典：tag -> 命中模式（检索加权 >> category 兜底）
TECH_TAG_PATTERNS: dict[str, list[str]] = {
    # crypto
    "RSA": [r"\bRSA\b", r"rsactf", r"openssl\s+rsa"],
    "AES": [r"\bAES\b", r"aes-.*cbc", r"aes-.*ecb"],
    "XOR": [r"\bXOR\b", r"异或"],
    "格密码": [r"\bLLL\b", r"lattice", r"格密码", r"sage.*matrix"],
    "Wiener": [r"wiener", r"维纳攻击"],
    "padding-oracle": [r"padding\s*oracle", r"pkcs#?7.*(错|pad)", r"padbuster"],
    "离散对数": [r"discrete\s+log", r"离散对数", r"\bDLP\b"],
    "椭圆曲线": [r"elliptic\s+curve", r"椭圆曲线", r"\bECC\b", r"secp256"],
    # web
    "SQLi": [r"\bsqlmap\b", r"sql\s*注入", r"union\s+select", r"\bSQLi\b", r"布尔盲注", r"时间盲注"],
    "XSS": [r"\bXSS\b", r"cross[- ]site\s+script"],
    "SSRF": [r"\bSSRF\b", r"server[- ]side\s+request"],
    "SSTI": [r"\bSSTI\b", r"模板注入", r"jinja", r"smarty"],
    "反序列化": [r"反序列化", r"deserializ", r"\bphar\b", r"ysoserial", r"unserialize"],
    "文件上传": [r"文件上传", r"upload.*(绕过|bypass)", r"\.htaccess"],
    "越权": [r"越权", r"\bIDOR\b", r"水平垂直越权"],
    "命令注入": [r"命令注入", r"command\s+injection", r"反弹\s*shell"],
    "XXE": [r"\bXXE\b", r"external\s+entity"],
    # pwn
    "ROP": [r"\bROP\b", r"ret2libc", r"ret2text", r"pwntools"],
    "格式化字符串": [r"格式化字符串", r"format\s+string", r"%n\s*写"],
    "堆利用": [r"tcache", r"fastbin", r"unsorted\s+bin", r"堆题", r"house\s+of"],
    "栈溢出": [r"栈溢出", r"stack\s+overflow", r"buffer\s+overflow", r"溢出点"],
    # reverse
    "UPX": [r"\bUPX\b", r"upx\s+-d"],
    "花指令": [r"花指令", r"junk\s+code", r"反调试"],
    "Android": [r"\bapk\b", r"jadx", r"\bfrida\b"],
    # misc
    "隐写": [r"隐写", r"steghide", r"zsteg", r"\bLSB\b", r"stegsolve"],
    "压缩包破解": [r"ARCHPR", r"hashcat", r"john", r"zip\s*密码", r"掩码攻击"],
    "编码": [r"base64", r"base32", r"栅栏密码", r"凯撒", r"rot13", r"摩斯", r"brainfuck"],
    "二维码": [r"二维码", r"\bQR\b", r"qrazybox"],
    "流量分析": [r"\bpcap\b", r"wireshark", r"流量分析", r"tshark"],
    "取证": [r"\bvolatility\b", r"内存取证", r"磁盘取证", r"forensic"],
}

#: 标签 → 一级分类（category 兜底用）
TAG_CATEGORY: dict[str, str] = {}
for _t in ("RSA", "AES", "XOR", "格密码", "Wiener", "padding-oracle", "离散对数", "椭圆曲线"):
    TAG_CATEGORY[_t] = "crypto"
for _t in ("SQLi", "XSS", "SSRF", "SSTI", "反序列化", "文件上传", "越权", "命令注入", "XXE"):
    TAG_CATEGORY[_t] = "web"
for _t in ("ROP", "格式化字符串", "堆利用", "栈溢出"):
    TAG_CATEGORY[_t] = "pwn"
for _t in ("UPX", "花指令", "Android"):
    TAG_CATEGORY[_t] = "reverse"
for _t in ("隐写", "压缩包破解", "编码", "二维码", "流量分析", "取证"):
    TAG_CATEGORY[_t] = "misc"


def redact_flags(text: str) -> str:
    """抹除 flag 形态内容（保留前缀与花括号骨架，值本体替换为占位符）。"""

    def _sub(match: re.Match[str]) -> str:
        value = match.group(0)
        prefix = value.split("{", 1)[0]
        return f"{prefix}{{<FLAG-REDACTED>}}"

    return _FLAG_RE.sub(_sub, text or "")


def extract_tags(text: str) -> list[str]:
    """按词典命中提取技术标签，按命中次数降序（命中多的更可能是本题主技）。"""
    lowered = (text or "").lower()
    scored: list[tuple[int, str]] = []
    for tag, patterns in TECH_TAG_PATTERNS.items():
        hits = sum(len(re.findall(p, lowered, re.I)) for p in patterns)
        if hits > 0:
            scored.append((hits, tag))
    scored.sort(reverse=True)
    return [tag for _, tag in scored[:8]]


def infer_category(text: str, tags: list[str] | None = None, *, default: str = "misc") -> str:
    """推断一级分类：显式标记 > 标签归属投票 > 默认 misc。"""
    lowered = (text or "")[:2000].lower()
    for cat in ("crypto", "web", "pwn", "reverse", "re", "misc", "forensics", "mobile"):
        if f"category:{cat}" in lowered or f"分类：{cat}" in lowered:
            return "reverse" if cat == "re" else ("misc" if cat == "forensics" else cat)
    votes: dict[str, int] = {}
    for tag in tags or []:
        cat = TAG_CATEGORY.get(tag)
        if cat:
            votes[cat] = votes.get(cat, 0) + 1
    if votes:
        return max(votes.items(), key=lambda kv: kv[1])[0]
    return default


_SUMMARY_HEADING_RE = re.compile(
    r"^\s*#{1,4}\s*(.*(思路|解题|解法|solution|writeup|步骤|分析|过程|exploitation).*)$",
    re.I | re.M,
)


def extract_summary(text: str, *, max_chars: int = 600) -> str:
    """提取解法路线骨架：优先取「思路/解法/Solution」标题下的条目行，回退到正文开头。"""
    body = text or ""
    match = _SUMMARY_HEADING_RE.search(body)
    lines: list[str] = []
    if match:
        rest = body[match.end():]
        for raw in rest.splitlines():
            line = raw.strip()
            if not line:
                if lines:
                    break
                continue
            if line.startswith("#"):  # 进入下一个大节
                break
            if re.match(r"^([-*+]|\d+[.、)])\s+", line):
                lines.append(re.sub(r"^([-*+]|\d+[.、)])\s+", "", line))
            elif len(line) > 24:  # 长段落行也计入
                lines.append(line)
            if sum(len(x) for x in lines) > max_chars:
                break
    if not lines:
        for raw in body.splitlines()[1:]:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if len(line) > 16:
                lines.append(line)
            if sum(len(x) for x in lines) > max_chars:
                break
    summary = "；".join(lines)[:max_chars]
    return redact_flags(summary)


def ingest_markdown(
    text: str,
    *,
    filename: str = "",
    title: str = "",
    category: str = "",
    source_type: str = "external",
    source_ref: str = "",
) -> dict[str, Any]:
    """解析 md 正文 → KB 文档元数据（不含落盘；正文由仓储层写文件）。"""
    body = (text or "").replace("\r\n", "\n").strip()
    if not body:
        raise ValueError("导入内容为空")
    resolved_title = (title or "").strip()
    if not resolved_title:
        m = re.search(r"^#\s+(.+)$", body, re.M)
        resolved_title = m.group(1).strip() if m else (filename or "未命名 writeup")
    tags = extract_tags(body)
    return {
        "title": resolved_title[:200],
        "category": (category or "").strip() or infer_category(body, tags),
        "tags": tags,
        "summary": extract_summary(body),
        "source_type": source_type,
        "source_ref": source_ref,
        "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        "chars": len(body),
        "body": body,
    }
