"""跨题经验自举（P2-12）：把"一题的经验"变成"下一题的先验"。

只做**确定性提炼**（不调 LLM，不额外烧 token）：

===========  ==================================================================
时机          产出
===========  ==================================================================
成功结束      ``path``    —— verified 的 Idea 链（顺序即解题路径）
              ``fact``    —— 带 evidence 的 observed 关键结论（最多 3 条）
失败/超时      ``excluded`` —— 被排除的路径（开局检查清单的负样本，价值同样高）
===========  ==================================================================

注入时机是 ``bootstrap``：题型匹配（category 相同 + 指纹覆盖率达标）才注入，
且**必须**带"仅供参考、不是本题事实"的措辞——跨题经验一旦被当成既成事实，
模型会跳过验证直接利用，那比没有经验更危险。

为什么用字符 2-gram 覆盖率而不是语义检索：题目卡文本短、术语密集（`/upload`、
`phar`、`pickle`），2-gram 在这种场景下的区分度足够，且完全确定性、可单测；
语义检索要依赖 embedding 服务，成本与不确定性都不划算。
"""

from __future__ import annotations

from typing import Any

from ..observer.detector import containment_ratio, normalize_text

__all__ = [
    "LESSON_EXCLUDED",
    "LESSON_FACT",
    "LESSON_PATH",
    "challenge_fingerprint",
    "extract_lessons",
    "match_lessons",
    "render_lessons",
]

LESSON_PATH = "path"
LESSON_FACT = "fact"
LESSON_EXCLUDED = "excluded"

#: 指纹最大长度（题目卡文本进 DB，不参与上下文）
FINGERPRINT_MAX = 500
#: 单条 lesson 正文上限（进上下文前还有 render 截断）
BODY_MAX = 600


def challenge_fingerprint(challenge: dict[str, Any] | None) -> str:
    """题目卡的归一化指纹（用于题型匹配，不进模型上下文）。"""
    if not challenge:
        return ""
    text = " ".join(
        str(challenge.get(key) or "") for key in ("name", "description", "target", "category")
    )
    return normalize_text(text)[:FINGERPRINT_MAX]


def _clip(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def extract_lessons(
    challenge: dict[str, Any] | None,
    *,
    ideas: list[dict[str, Any]],
    memories: list[dict[str, Any]],
    verdict: str,
    challenge_id: str = "",
) -> list[dict[str, Any]]:
    """从一次挑战的账本里提炼可复用经验（确定性、幂等、无 IO）。

    返回的每一项都是 ``LessonRepo.add`` 的关键字参数。
    """
    category = str((challenge or {}).get("category") or "misc")
    fingerprint = challenge_fingerprint(challenge)
    source = challenge_id or str((challenge or {}).get("id") or "")
    lessons: list[dict[str, Any]] = []

    # 1) 解题路径：verified 的 Idea 按收尾时间排序 = 实际走通的顺序
    verified = sorted(
        (i for i in ideas or [] if str(i.get("status")) == "verified"),
        key=lambda i: str(i.get("lastTransitionAt") or i.get("createdAt") or ""),
    )
    if verified:
        steps = " → ".join(_clip(str(i.get("text") or ""), 60) for i in verified[:6])
        evidence = "; ".join(
            _clip(str((i.get("meta") or {}).get("last_outcome_summary") or ""), 80)
            for i in verified[:3]
            if (i.get("meta") or {}).get("last_outcome_summary")
        )
        lessons.append(
            {
                "category": category,
                "kind": LESSON_PATH,
                "title": f"解题路径（{len(verified)} 步）：{steps}",
                "body": _clip(evidence, BODY_MAX),
                "fingerprint": fingerprint,
                "source_challenge_id": source,
                "verdict": verdict,
            }
        )

    # 2) 关键事实：只取带 evidence 的 observed 结论（可复现的才算经验）
    facts = [
        m
        for m in memories or []
        if str(m.get("kind")) == "fact"
        and str(m.get("confidence") or "observed") != "inferred"
        and str(m.get("evidence") or "").strip()
    ]
    if facts:
        head = facts[0]
        body = "\n".join(
            f"- {_clip(str(m.get('summary') or ''), 90)}（证据：{_clip(str(m.get('evidence') or ''), 100)}）"
            for m in facts[:3]
        )
        lessons.append(
            {
                "category": category,
                "kind": LESSON_FACT,
                "title": f"可复现的关键结论：{_clip(str(head.get('summary') or ''), 70)}",
                "body": _clip(body, BODY_MAX),
                "fingerprint": fingerprint,
                "source_challenge_id": source,
                "verdict": verdict,
            }
        )

    # 3) 已排除路径：失败题的主要价值（防止下一题重复踩坑）
    failures = [m for m in memories or [] if str(m.get("kind")) == "failure"]
    if failures:
        body = "\n".join(
            f"- {_clip(str(m.get('summary') or ''), 110)}" for m in failures[:5]
        )
        lessons.append(
            {
                "category": category,
                "kind": LESSON_EXCLUDED,
                "title": f"已排除 {len(failures)} 条路径（同类题开局先看这里）",
                "body": _clip(body, BODY_MAX),
                "fingerprint": fingerprint,
                "source_challenge_id": source,
                "verdict": verdict,
            }
        )
    return lessons


def match_lessons(
    lessons: list[dict[str, Any]],
    challenge: dict[str, Any] | None,
    *,
    threshold: float = 0.3,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """按题型严格匹配（category 相同 + 指纹覆盖率 ≥ 阈值），返回最相关的几条。"""
    if not lessons or limit <= 0:
        return []
    category = str((challenge or {}).get("category") or "")
    probe = challenge_fingerprint(challenge)
    scored: list[tuple[float, int, dict[str, Any]]] = []
    for index, lesson in enumerate(lessons):
        if category and str(lesson.get("category") or "") != category:
            continue
        score = containment_ratio(probe, str(lesson.get("fingerprint") or "")) if probe else 0.0
        if score < threshold:
            continue
        scored.append((score, index, lesson))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [lesson for _score, _index, lesson in scored[:limit]]


def render_lessons(lessons: list[dict[str, Any]], *, limit: int = 3) -> str:
    """渲染成注入 bootstrap 的经验块（**必须**保留免责措辞）。"""
    if not lessons:
        return ""
    labels = {LESSON_PATH: "路径", LESSON_FACT: "事实", LESSON_EXCLUDED: "排除"}
    lines = [
        "【同类题经验（来自历史题目的自动提炼）】",
        "⚠️ 这些是**别的题目**的结论，不是本题事实：只能用来决定「先查什么」，"
        "任何一条都必须在本题目上重新验证后才可写成 fact。",
    ]
    for lesson in lessons[: max(1, limit)]:
        label = labels.get(str(lesson.get("kind") or ""), "经验")
        lines.append(f"- [{label}] {_clip(str(lesson.get('title') or ''), 200)}")
        body = str(lesson.get("body") or "").strip()
        if body:
            for row in body.splitlines()[:4]:
                lines.append(f"  {_clip(row, 160)}")
    return "\n".join(lines)
