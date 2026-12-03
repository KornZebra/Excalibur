"""目标量化验收：把"拿到 flag 就算成功"升级为"拿够目标 flag 才算成功"。

为什么需要这一层
----------------
此前的终止判定是 ``flag_verified = any(validated)``——只要交出**任意一个**已验证 flag，
控制回路就判 ``TERMINATE_SUCCESS`` 并归档。对单 flag 题目完全正确，但对多 flag 场景
（多阶段渗透 / AWD 多目标 / 一台机器多个容器）是致命的：第一个 flag 一交，整场探索结束，
剩下的目标再也没人去过——成功率被"提前宣布成功"直接吃掉。

设计约束
--------
- **纯函数**：不碰 IO、不碰时钟，便于穷举单测；
- **默认零行为变化**：只有 "目标 flag 数 > 1" 时才改变判定，单 flag 题与旧行为完全一致；
- **可解释**：解析不到就退回 1，并容忍模型/人工写进描述的各种措辞；上限 32 防止把
  "共 5 个 flag，第 999 行" 这类文本误解析成大数。

目标数解析优先级：``meta.requiredFlags`` > 描述/名称里的数字 > 1。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

__all__ = [
    "DEFAULT_REQUIRED_FLAGS",
    "MAX_REQUIRED_FLAGS",
    "GoalProgress",
    "parse_required_flags",
    "validated_flag_values",
]

DEFAULT_REQUIRED_FLAGS = 1
#: 解析上限：超过这个数一定是文本误匹配（真实题目很少要求 32 个 flag）
MAX_REQUIRED_FLAGS = 32

#: 常见写法："共 3 个 flag" / "3 flags" / "flag ×2" / "1/3 flags"
_COUNT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(\d+)\s*(?:个|枚|面|组)\s*flags?"),
    re.compile(r"(\d+)\s*flags?\b"),
    re.compile(r"flags?\s*[×x*]\s*(\d+)"),
    re.compile(r"共\s*(\d+)\s*(?:个|枚)?\s*flag"),
)


@dataclass(frozen=True)
class GoalProgress:
    """当前目标进度（写进快照，供事件/日志/Worker 交接使用）。"""

    have: int = 0
    required: int = DEFAULT_REQUIRED_FLAGS

    @property
    def satisfied(self) -> bool:
        return self.have >= max(1, self.required)

    @property
    def remaining(self) -> int:
        return max(0, max(1, self.required) - self.have)

    @property
    def partial(self) -> bool:
        """拿到了一部分但没达标——这是"提前成功"最容易发生的区间。"""
        return 0 < self.have < max(1, self.required)

    def brief(self) -> str:
        required = max(1, self.required)
        if required <= 1:
            return "已验证 flag" if self.have else "尚未取得 flag"
        return f"已验证 {self.have}/{required} 个 flag（还差 {self.remaining} 个）"

    def to_dict(self) -> dict[str, Any]:
        return {
            "have": self.have,
            "required": max(1, self.required),
            "remaining": self.remaining,
            "satisfied": self.satisfied,
        }


def parse_required_flags(challenge: dict[str, Any] | None) -> int:
    """解析目标 flag 数（解析不到按 1 处理）。"""
    if not challenge:
        return DEFAULT_REQUIRED_FLAGS
    meta = challenge.get("meta") or {}
    if isinstance(meta, dict):
        for key in ("requiredFlags", "required_flags", "flagCount", "flag_count"):
            raw = meta.get(key)
            if raw is None:
                continue
            try:
                value = int(str(raw).strip())
            except (TypeError, ValueError):
                continue
            if 1 <= value <= MAX_REQUIRED_FLAGS:
                return value
    text = " ".join(str(challenge.get(key) or "") for key in ("description", "name")).lower()
    for pattern in _COUNT_PATTERNS:
        for match in pattern.finditer(text):
            try:
                value = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if 1 <= value <= MAX_REQUIRED_FLAGS:
                return value
    return DEFAULT_REQUIRED_FLAGS


def validated_flag_values(flags: list[dict[str, Any]] | None) -> list[str]:
    """已通过校验的 flag 值（去重：同一 flag 可能被提交多次）。"""
    seen: dict[str, None] = {}
    for flag in flags or []:
        if not flag.get("validated"):
            continue
        value = str(flag.get("value") or "").strip()
        if value:
            seen.setdefault(value, None)
    return list(seen)


def goal_progress(flags: list[dict[str, Any]] | None, required: int) -> GoalProgress:
    return GoalProgress(have=len(validated_flag_values(flags)), required=max(1, int(required or 1)))
