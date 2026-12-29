#!/usr/bin/env python3
"""从 JS/HTML 采集静态资源引用、隐藏路径与硬编码线索（标准库，零外部依赖）。

用法：python3 harvest_static.py <文件或目录> [输出 JSON 路径]
输出为候选线索，需由 Agent 用确定性请求/工具复核，不得直接当作结论。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ASSET_RE = re.compile(r"""["'`]([^"'`\s<>]{2,200}\.(?:js|css|map|json|png|jpg|svg|zip|tar|gz|bak|old|swp))(?:\?[^"'`\s]*)?["'`]""", re.I)
HIDDEN_RE = re.compile(r"""["'`](/[A-Za-z0-9_./-]*(?:admin|backup|debug|test|secret|flag|config|\.git|\.env)[A-Za-z0-9_./-]*)["'`]""", re.I)
SECRET_RE = re.compile(r"(?i)\b(api[_-]?key|secret|token|password|passwd|flag)\s*[:=]\s*['\"]([^'\"]{4,120})['\"]")
TEXT_SUFFIX = {".js", ".mjs", ".ts", ".html", ".htm", ".json", ".css", ".txt", ".py"}


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法: harvest_static.py <文件或目录> [输出.json]", file=sys.stderr)
        return 2
    target = Path(argv[1])
    files = [target] if target.is_file() else [
        p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in TEXT_SUFFIX
    ]
    assets: set[str] = set()
    hidden: set[str] = set()
    secrets: list[dict[str, str]] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        assets.update(m.group(1) for m in ASSET_RE.finditer(text))
        hidden.update(m.group(1) for m in HIDDEN_RE.finditer(text))
        for m in SECRET_RE.finditer(text):
            secrets.append({"file": str(path), "key": m.group(1), "value": m.group(2)[:120]})
    result = {
        "assets": sorted(assets)[:200],
        "hiddenPaths": sorted(hidden)[:200],
        "hardcodedHints": secrets[:100],
    }
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if len(argv) >= 3:
        Path(argv[2]).write_text(payload, encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
