"""知识库（KB）：外源 writeup 全局参考库。"""

from .ingest import (
    extract_summary,
    extract_tags,
    infer_category,
    ingest_markdown,
    redact_flags,
)

__all__ = [
    "extract_summary",
    "extract_tags",
    "infer_category",
    "ingest_markdown",
    "redact_flags",
]
