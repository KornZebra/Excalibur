"""Memory 类型学：``fact | evidence | failure | note | hint``。

Memory 是"已确认/已发生"的事实记录，**追加式不可变**（只能新增，不能改写历史条目），
这样调度回路才能把 failure 当作"此路不通"的可靠依据。

类型语义：
- ``fact``     已确认的事实（可复用的结论，例如"目标为 Flask 2.0.1 且 /login 存在注入"）
- ``evidence`` 证据要点（命令输出的关键片段，指向落盘日志）
- ``failure``  此路不通（已排除的路径，**防止重复踩坑**）
- ``note``     观察（尚未确认的线索）
- ``hint``     人类提示（人在回路从"闸门"扩展为"导师"，优先级最高）
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .clock import now_iso

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查
    from ..storage.repos import Repos

__all__ = [
    "CONFIDENCE_INFERRED",
    "CONFIDENCE_OBSERVED",
    "MEMORY_PRIORITY",
    "PRIVILEGED_SOURCES",
    "MemoryKind",
    "MemoryService",
    "MemoryWriteError",
    "coerce_confidence",
    "diversify_by_source",
]


class MemoryKind(StrEnum):
    """Memory 类型。"""

    FACT = "fact"
    EVIDENCE = "evidence"
    FAILURE = "failure"
    NOTE = "note"
    HINT = "hint"


#: 渲染排序优先级（数值越大越靠前）：hint > failure > fact/evidence > note
MEMORY_PRIORITY: dict[str, int] = {
    MemoryKind.HINT.value: 4,
    MemoryKind.FAILURE.value: 3,
    MemoryKind.FACT.value: 2,
    MemoryKind.EVIDENCE.value: 2,
    MemoryKind.NOTE.value: 1,
}

#: 只有人类/系统通道能写入的来源（agent 不得伪造，避免污染 hint）
PRIVILEGED_SOURCES: frozenset[str] = frozenset({"human", "system"})

#: v12：结论置信度——实际观测到（observed）还是推断出来（inferred）。
#: 只有 observed 才能支撑把 Idea 判成 verified（见 idea_transition 的校验）。
CONFIDENCE_OBSERVED = "observed"
CONFIDENCE_INFERRED = "inferred"
CONFIDENCES: frozenset[str] = frozenset({CONFIDENCE_OBSERVED, CONFIDENCE_INFERRED})


class MemoryWriteError(ValueError):
    """非法的 Memory 写入。"""


def coerce_confidence(value: str | None) -> str:
    """归一化置信度（未知值按 observed 处理，避免旧调用方全被拒）。"""
    text = str(value or "").strip().lower()
    return text if text in CONFIDENCES else CONFIDENCE_OBSERVED


def coerce_kind(value: str | MemoryKind) -> MemoryKind:
    if isinstance(value, MemoryKind):
        return value
    text = str(value or "").strip().lower()
    try:
        return MemoryKind(text)
    except ValueError as exc:
        allowed = "/".join(k.value for k in MemoryKind)
        raise MemoryWriteError(f"未知的 memory 类型：{value!r}（可选：{allowed}）") from exc


def diversify_by_source(memories: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """按"产出它的方向（fromIdeaId）"轮转取样，让 N 条结论尽量覆盖 N 个方向。

    动机：一处入口常被反复确认出 5~6 条琐碎事实。按"最近优先"取 6 条，Worker 就只能看到
    一个方向；轮转之后同样 6 条覆盖 6 个方向，等于用同样的 token 换更大的视野。
    同一方向内部的顺序仍是时间倒序（同方向的上下文本来该放一起看）。

    没有来源（``fromIdeaId`` 为空）的条目**不参与轮转**、优先全部保留：它们通常是
    bootstrap 阶段的全局结论（技术栈、可达性、凭据），价值高于某个方向的过程细节。
    """
    if limit <= 0:
        return []
    globals_: list[dict[str, Any]] = []
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for memory in memories:
        source = str(memory.get("fromIdeaId") or "").strip()
        if not source:
            globals_.append(memory)
            continue
        if source not in groups:
            groups[source] = []
            order.append(source)
        groups[source].append(memory)

    picked: list[dict[str, Any]] = list(globals_[:limit])
    seen = {id(m) for m in picked}
    while len(picked) < limit:
        progressed = False
        for source in order:
            if len(picked) >= limit:
                break
            bucket = groups[source]
            if not bucket:
                continue
            item = bucket.pop(0)
            if id(item) in seen:
                continue
            picked.append(item)
            progressed = True
        if not progressed:
            break
    return picked


class MemoryService:
    """Memory 写入与查询（追加式）。"""

    def __init__(self, repos: Repos) -> None:
        self.repos = repos

    async def write(
        self,
        challenge_id: str,
        kind: str | MemoryKind,
        summary: str,
        *,
        body: str = "",
        source: str = "agent",
        solver_run_id: str | None = None,
        actor: str = "agent",
        allow_privileged_source: bool = False,
        asset: str = "",
        confidence: str = CONFIDENCE_OBSERVED,
        evidence: str = "",
    ) -> dict[str, Any]:
        """追加一条 Memory。

        ``hint`` 必须由人类/系统通道写入（``allow_privileged_source=True``），
        否则任何能调用工具的模型都能伪造"人类提示"，破坏人在回路的可信度。
        """
        resolved = coerce_kind(kind)
        clean_summary = " ".join((summary or "").split())
        if not clean_summary:
            raise MemoryWriteError("memory summary 不能为空（必须写清：什么 + 在哪 + 如何验证）")
        if len(clean_summary) > 500:
            clean_summary = clean_summary[:497] + "…"

        normalized_source = (source or "agent").strip().lower() or "agent"
        if resolved is MemoryKind.HINT and normalized_source not in PRIVILEGED_SOURCES:
            raise MemoryWriteError("hint 只能由人类/系统通道写入（agent 不得伪造人类提示）")
        if normalized_source in PRIVILEGED_SOURCES and not allow_privileged_source:
            raise MemoryWriteError(f"来源 {normalized_source} 属于特权通道，当前调用方无权写入")
        clean_confidence = coerce_confidence(confidence)
        clean_evidence = " ".join((evidence or "").split())[:400]
        memory = await self.repos.memories.append(
            challenge_id=challenge_id,
            kind=resolved.value,
            summary=clean_summary,
            body=body or "",
            source=normalized_source,
            solver_run_id=solver_run_id,
            confidence=clean_confidence,
            evidence=clean_evidence,
        )
        # v11：资产锚点在业务层落索引，所有写入路径（工具/系统/人工）都能被覆盖度视图看到
        clean_asset = " ".join((asset or "").split())[:200]
        if clean_asset:
            try:
                await self.repos.asset_index.record(challenge_id, clean_asset, "memory", str(memory["id"]))
            except Exception:  # noqa: BLE001 - 索引失败不影响 Memory 本体
                pass
        return memory

    # ------------------------------------------------------------------
    async def recent(
        self,
        challenge_id: str,
        *,
        limit: int = 6,
        kinds: list[str] | None = None,
        diversify: bool = True,
    ) -> list[dict[str, Any]]:
        """按渲染优先级取最近若干条（同 kind 内按时间倒序）。

        ``diversify=True``（默认）时按来源方向轮转，避免同一方向的琐碎结论挤掉其他方向
        ——账本越用越厚时，这一步决定 Worker 每轮看到的 6 条是否有信息量。
        """
        rows = await self.repos.memories.list(challenge_id, kinds=kinds, limit=max(limit * 6, 24))
        rows.sort(key=lambda m: (MEMORY_PRIORITY.get(m["kind"], 0), m.get("createdAt") or ""), reverse=True)
        if not diversify:
            return rows[:limit]
        return diversify_by_source(rows, limit)

    async def query(
        self,
        challenge_id: str,
        *,
        kinds: list[str] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """结构化查询（供 blackboard_query 工具与 API 使用），按时间倒序。"""
        return await self.repos.memories.list(challenge_id, kinds=kinds, limit=limit)

    async def counts(self, challenge_id: str) -> dict[str, int]:
        return await self.repos.memories.count_by_kind(challenge_id)

    async def failures(self, challenge_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """已排除的路径（Observer 的 D3 重复踩坑检测依据）。"""
        return await self.repos.memories.list(challenge_id, kinds=[MemoryKind.FAILURE.value], limit=limit)

    def stamp(self) -> str:
        return now_iso()
