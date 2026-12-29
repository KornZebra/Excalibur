#!/usr/bin/env python3
"""从 JS/HTML 提取候选 API 路由与方法（标准库，零外部依赖）。

用法：python3 extract_routes.py <文件或目录> [输出 JSON 路径]
仅用于授权 CTF 靶场与本地附件静态分析。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROUTE_RE = re.compile(
    r"""["'`](/(?:api|admin|auth|login|register|upload|download|debug|internal|graphql|v\d+)[A-Za-z0-9_./{}$:-]*)["'`]""",
    re.IGNORECASE,
)
METHOD_RE = re.compile(r"\b(method|type)\s*[:=]\s*['\"](GET|POST|PUT|PATCH|DELETE)['\"]", re.I)
PARAM_RE = re.compile(r"\b(?:params|data|body|query)\s*[:=]\s*\{([^{}]{1,400})\}", re.I)
TEXT_SUFFIX = {".js", ".mjs", ".ts", ".html", ".htm", ".json", ".jsx", ".tsx", ".txt", ".py"}


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法: extract_routes.py <文件或目录> [输出.json]", file=sys.stderr)
        return 2
    target = Path(argv[1])
    files = [target] if target.is_file() else [
        p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in TEXT_SUFFIX
    ]
    routes: dict[str, dict[str, object]] = {}
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        methods = sorted({m.group(2).upper() for m in METHOD_RE.finditer(text)})
        params = sorted({k.strip().split(":")[0].strip().strip("\"'") for m in PARAM_RE.finditer(text) for k in m.group(1).split(",") if k.strip()})
        for match in ROUTE_RE.finditer(text):
            route = match.group(1)
            entry = routes.setdefault(route, {"route": route, "methods": [], "params": [], "sources": []})
            entry["methods"] = sorted(set(entry["methods"]) | set(methods))  # type: ignore[arg-type]
            entry["params"] = sorted(set(entry["params"]) | set(params))[:20]  # type: ignore[arg-type]
            sources = entry["sources"]
            assert isinstance(sources, list)
            if str(path) not in sources:
                sources.append(str(path))
    result = {
        "count": len(routes),
        "routes": sorted(routes.values(), key=lambda x: str(x["route"])),
    }
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    if len(argv) >= 3:
        Path(argv[2]).write_text(payload, encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
