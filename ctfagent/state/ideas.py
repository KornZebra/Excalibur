"""Idea 状态机：``pending → testing → {verified | failed | exhausted | blocked | stopped | skipped}``。

Idea 表示"接下来该往哪走"的假设，是 Dispatcher 的**调度依据**；与表示"已确认事实"的
Memory 严格分离。本模块只负责状态机的合法性与联动（转 verified/failed 时自动写一条
Memory），持久化交给 :class:`~ctfagent.storage.repos.IdeaRepo`。

v12 终态语义（``solver.terminal_states_v2``）区分"这条路走不通"与"这条路只探到一半"：

===========  ================================================  ==================
状态         语义                                              后续调度
===========  ================================================  ==================
verified     走通，产出 fact/flag                              终态
failed       已排除（含证据），重派预算耗尽                     终态
exhausted    步数/墙钟掐断，有部分认知                           可重派（attempt+1）
blocked      基础设施/模型故障，未真正探成                       可退避重派（受退避窗约束）
stopped      人工/调度停止                                      人工恢复后可重派
skipped      未被验证就归档（挑战结束）                          终态
===========  ================================================  ==================

``exhausted`` / ``blocked`` / ``stopped`` 是**可重派状态**（``RETRYABLE_STATUSES``），
不在 ``TERMINAL_STATUSES`` 里；它们加上 ``attempt/max_attempts`` 一起构成"掐断回收"的依据。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .clock import now_iso
from .memory import MemoryKind, MemoryService

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查
    from ..storage.repos import Repos

__all__ = [
    "ALLOWED_TRANSITIONS",
    "AUTO_MEMORY_KIND",
    "CONTRACT_FIELDS",
    "DEFAULT_MAX_ATTEMPTS",
    "RETRYABLE_STATUSES",
    "TERMINAL_STATUSES",
    "IdeaService",
    "IdeaStatus",
    "IdeaTransitionError",
    "TransitionResult",
    "UpsertResult",
    "coerce_status",
    "normalize_dependencies",
    "retry_budget_left",
    "status_for_outcome",
]


class IdeaStatus(StrEnum):
    """Idea 生命周期状态。"""

    PENDING = "pending"
    TESTING = "testing"
    VERIFIED = "verified"
    FAILED = "failed"
    SKIPPED = "skipped"
    # ---- v12：终态语义分流（可重派的"未探成"三态）----
    EXHAUSTED = "exhausted"
    BLOCKED = "blocked"
    STOPPED = "stopped"


#: 终态：不再接受任何转换
TERMINAL_STATUSES: frozenset[IdeaStatus] = frozenset(
    {IdeaStatus.VERIFIED, IdeaStatus.FAILED, IdeaStatus.SKIPPED}
)

#: 可重派状态：不是"这条路走不通"，而是"这次没探成"——允许回到 testing 重试
RETRYABLE_STATUSES: frozenset[IdeaStatus] = frozenset(
    {IdeaStatus.EXHAUSTED, IdeaStatus.BLOCKED, IdeaStatus.STOPPED}
)

#: 单条方向的默认可尝试次数（含首次）。``attempt`` 在派发时 +1，达到上限转 failed
DEFAULT_MAX_ATTEMPTS: int = 2

#: 合法转换表（单测按此真值表逐项断言）
ALLOWED_TRANSITIONS: dict[IdeaStatus, frozenset[IdeaStatus]] = {
    # 未验证的方向可以直接跳过（例如发现前提不成立），但只能由 pending 直接跳过
    IdeaStatus.PENDING: frozenset({IdeaStatus.TESTING, IdeaStatus.SKIPPED}),
    IdeaStatus.TESTING: frozenset(
        {
            IdeaStatus.VERIFIED,
            IdeaStatus.FAILED,
            IdeaStatus.SKIPPED,
            IdeaStatus.EXHAUSTED,
            IdeaStatus.BLOCKED,
            IdeaStatus.STOPPED,
        }
    ),
    # 可重派：回到 testing 续跑（attempt 由服务层累加）；预算耗尽仍可被判定 failed
    IdeaStatus.EXHAUSTED: frozenset({IdeaStatus.TESTING, IdeaStatus.FAILED, IdeaStatus.SKIPPED}),
    IdeaStatus.BLOCKED: frozenset({IdeaStatus.TESTING, IdeaStatus.FAILED, IdeaStatus.SKIPPED}),
    IdeaStatus.STOPPED: frozenset({IdeaStatus.TESTING, IdeaStatus.SKIPPED}),
    IdeaStatus.VERIFIED: frozenset(),
    IdeaStatus.FAILED: frozenset(),
    IdeaStatus.SKIPPED: frozenset(),
}

#: 转换到该状态时必须已有认领者（solver_run）
REQUIRES_CLAIM: frozenset[IdeaStatus] = frozenset({IdeaStatus.TESTING})

#: 转换到该状态时自动补写一条 Memory（联动，防漏记）。
#: 注意：``exhausted`` / ``blocked`` / ``stopped`` **不**联动写 failure——
#: failure 账本被 Observer D3 当作"已排除路径"比对，"没探完"混进去会误伤后续判重。
AUTO_MEMORY_KIND: dict[IdeaStatus, MemoryKind] = {
    IdeaStatus.VERIFIED: MemoryKind.FACT,
    IdeaStatus.FAILED: MemoryKind.FAILURE,
}

#: Solver 结束原因 → Idea 终态（系统兜底收尾用；未知原因保守判 ``exhausted``，可重派）
_OUTCOME_STATUS: dict[str, IdeaStatus] = {
    # 正常结束但零写回：多半是空转收尾，不当作"已排除"，留一次重派机会
    "done": IdeaStatus.EXHAUSTED,
    "hard_timeout": IdeaStatus.EXHAUSTED,
    "soft_timeout_no_progress": IdeaStatus.EXHAUSTED,
    "runner_max_iterations": IdeaStatus.EXHAUSTED,
    "max_iterations": IdeaStatus.EXHAUSTED,
    "timeout": IdeaStatus.EXHAUSTED,
    # 基础设施/模型故障：本方向根本没被真正验证过
    "error": IdeaStatus.BLOCKED,
    "runner_error": IdeaStatus.BLOCKED,
    # 人工/调度停止
    "cancelled": IdeaStatus.STOPPED,
    "stopped": IdeaStatus.STOPPED,
}


def status_for_outcome(outcome: str) -> IdeaStatus:
    """结束原因 → 兜底终态（纯函数）。"""
    return _OUTCOME_STATUS.get((outcome or "").strip().lower(), IdeaStatus.EXHAUSTED)


def retry_budget_left(attempt: int, max_attempts: int) -> int:
    """剩余可重派次数（``attempt`` 已含首次尝试）。"""
    return max(0, int(max_attempts or DEFAULT_MAX_ATTEMPTS) - int(attempt or 0))


class IdeaTransitionError(ValueError):
    """非法状态转换。"""


def normalize_dependencies(raw: Any, *, max_items: int = 16) -> list[str]:
    """规范化 Idea / Todo 的前置依赖。

    支持三种前缀（缺省按 ``idea:`` 处理）：

    - ``idea:<id>``：前置方向必须 ``verified`` 才算满足；``failed/skipped`` 视为死结；
    - ``todo:<id>``：前置 todo 必须 ``completed``；
    - ``fact:<关键词>``：账本中需存在包含该关键词的 fact/evidence Memory。

    仅做格式规范化与去重，不做存在性校验（后者由控制层的纯函数完成）。
    """
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        items = []
    result: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        lowered = text.lower()
        if lowered.startswith("idea:"):
            normalized = "idea:" + text[5:].strip()
        elif lowered.startswith("todo:"):
            normalized = "todo:" + text[5:].strip()
        elif lowered.startswith("fact:"):
            normalized = "fact:" + text[5:].strip()[:120]
        else:
            normalized = "idea:" + text[:120]
        if normalized.endswith(":") or normalized in result:
            continue
        result.append(normalized)
        if len(result) >= max_items:
            break
    return result


def coerce_status(value: str | IdeaStatus) -> IdeaStatus:
    """把字符串转成 :class:`IdeaStatus`；非法值抛出 :class:`IdeaTransitionError`。"""
    if isinstance(value, IdeaStatus):
        return value
    text = str(value or "").strip().lower()
    try:
        return IdeaStatus(text)
    except ValueError as exc:
        allowed = "/".join(s.value for s in IdeaStatus)
        raise IdeaTransitionError(f"未知的 idea 状态：{value!r}（可选：{allowed}）") from exc


@dataclass
class TransitionResult:
    """一次状态转换的结果（含联动写入的 Memory）。"""

    idea: dict[str, Any]
    from_status: IdeaStatus
    to_status: IdeaStatus
    memory: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class UpsertResult:
    """一次方向声明的结果（含契约校验与去重信息）。"""

    idea: dict[str, Any]
    created: bool
    #: 命中的相近方向 id（去重/复核血缘）
    dedupe_of: str = ""
    similarity: float = 0.0
    #: 契约缺失字段（strict=False 时只提示不拒绝）
    missing_fields: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    #: 本次强制补上的血缘（复核关系）
    review_of: tuple[str, ...] = ()


#: 意图契约 v2 的必填字段（缺任意一个都难以被验证/去重/续派）
CONTRACT_FIELDS: tuple[str, ...] = ("hypothesis", "verify_method", "expected_evidence")


def _clean(value: Any, limit: int = 300) -> str:
    return " ".join(str(value or "").split())[:limit]


def _asset_compatible(left: str, right: str) -> bool:
    """两个资产是否"指向同一个入口"（空资产视为兼容，避免旧数据被绕过去重）。"""
    a, b = _clean(left, 200).lower(), _clean(right, 200).lower()
    if not a or not b:
        return True
    return a == b or a in b or b in a


class IdeaService:
    """Idea 状态机服务（业务规则唯一入口）。"""

    def __init__(self, repos: Repos) -> None:
        self.repos = repos
        self.memories = MemoryService(repos)

    # ------------------------------------------------------------------
    async def upsert(
        self,
        challenge_id: str,
        text: str,
        *,
        idea_id: str | None = None,
        created_by: str = "agent",
        depends_on: list[str] | None = None,
        asset: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """声明一个新方向；同文本去重。返回 ``(idea, created)``。

        ``depends_on`` / ``asset`` 属于 v11 扩展元数据：命中去重时也会合并更新，
        这样模型分两次声明同一方向时不会因为重复调用而丢失依赖或资产锚点。
        """
        clean = " ".join((text or "").split())
        if not clean:
            raise IdeaTransitionError("idea 文本不能为空（必须是一句可验证的假设）")
        deps = normalize_dependencies(depends_on)
        clean_asset = " ".join((asset or "").split())[:200]
        patch: dict[str, Any] = {}
        if deps:
            patch["depends_on"] = deps
        if clean_asset:
            patch["asset"] = clean_asset

        if idea_id:
            existing = await self.repos.ideas.get(idea_id)
            if existing is None:
                raise IdeaTransitionError(f"idea 不存在：{idea_id}")
            if patch:
                existing = await self.repos.ideas.update_meta(idea_id, patch) or existing
            if clean_asset:
                await self._index_asset(challenge_id, clean_asset, str(existing["id"]))
            return existing, False
        found = await self.repos.ideas.find_by_text(challenge_id, clean)
        if found is not None:
            if patch:
                found = await self.repos.ideas.update_meta(str(found["id"]), patch) or found
            if clean_asset:
                await self._index_asset(challenge_id, clean_asset, str(found["id"]))
            return found, False
        idea = await self.repos.ideas.create(
            challenge_id=challenge_id,
            text=clean,
            created_by=created_by or "agent",
            meta=patch,
        )
        if clean_asset:
            await self._index_asset(challenge_id, clean_asset, str(idea["id"]))
        return idea, True

    async def _index_asset(self, challenge_id: str, asset: str, idea_id: str) -> None:
        try:
            await self.repos.asset_index.record(challenge_id, asset, "idea", idea_id)
        except Exception:  # noqa: BLE001 - 索引失败不影响 Idea 本体
            pass

    # ------------------------------------------------------------------
    # 意图契约 v2（结构化声明 + 确定性去重）
    # ------------------------------------------------------------------
    async def upsert_contract(
        self,
        challenge_id: str,
        text: str,
        *,
        hypothesis: str = "",
        verify_method: str = "",
        expected_evidence: str = "",
        parent_ids: list[str] | None = None,
        asset: str = "",
        depends_on: list[str] | None = None,
        idea_id: str | None = None,
        created_by: str = "agent",
        strict: bool = True,
        dedupe: bool = True,
        reject_threshold: float = 0.85,
        review_threshold: float = 0.6,
    ) -> UpsertResult:
        """声明一个方向，并按**代码**校验契约、去重。

        为什么不用提示词约束：模型换种说法声明同一方向是长尾行为，靠 LLM 自我比对既贵
        也不可靠；这里用归一化相似度做确定性判重（复用 Observer 的 ``similarity``）。

        去重规则：

        - ``相似度 ≥ reject_threshold`` 且资产兼容 → **不再新建**，返回已有方向并提示
          "改为复核或换打法"（避免 3 个 Solver 用不同措辞抢同一条路）；
        - ``review_threshold ≤ 相似度 < reject_threshold`` → 允许新建，但强制补上
          ``parent_ids=idea:<已有方向>``，形成复核血缘（后续可统计死路重复率）。

        ``strict=True`` 时缺 ``hypothesis/verify_method/expected_evidence`` 直接拒绝；
        ``strict=False`` 时只把缺失项放进 ``missing_fields`` 提示模型补全。
        """
        clean = _clean(text)
        if not clean:
            raise IdeaTransitionError("idea 文本不能为空（必须是一句可验证的假设）")
        contract = {
            "hypothesis": _clean(hypothesis),
            "verify_method": _clean(verify_method),
            "expected_evidence": _clean(expected_evidence),
        }
        missing = tuple(name for name in CONTRACT_FIELDS if not contract[name])
        if missing and strict and not idea_id:
            raise IdeaTransitionError(
                "意图契约缺字段："
                + "、".join(missing)
                + "。一条方向必须能回答「假设是什么 / 怎么验证 / 看到什么算成立」，"
                "否则既无法去重也无法续派。请补齐后重试（hypothesis 可就是 text 的展开）：\n"
                "  text=…, hypothesis=…, verify_method=（命令或请求形态）, "
                "expected_evidence=（flag/回显/报错特征）"
            )

        clean_asset = _clean(asset, 200)
        deps = normalize_dependencies(depends_on)
        parents = [p for p in (_clean(x, 120) for x in (parent_ids or [])) if p]

        # ---- 去重（只在新建时判定；显式 idea_id 表示"我在补充/更新"）----
        dedupe_of = ""
        similarity_score = 0.0
        if dedupe and not idea_id:
            candidate, similarity_score = await self._most_similar(challenge_id, clean)
            if (
                candidate is not None
                and similarity_score >= reject_threshold
                and _asset_compatible(clean_asset, str((candidate.get("meta") or {}).get("asset") or ""))
            ):
                dedupe_of = str(candidate["id"])
                patch = self._contract_patch(
                    contract, deps, clean_asset, parents + [f"idea:{dedupe_of}"]
                )
                merged = await self.repos.ideas.update_meta(dedupe_of, patch) or candidate
                return UpsertResult(
                    idea=merged,
                    created=False,
                    dedupe_of=dedupe_of,
                    similarity=round(similarity_score, 3),
                    missing_fields=missing,
                    warnings=(
                        f"已有相近方向 {dedupe_of}（相似度 {similarity_score:.2f}）："
                        "本次未新建。要推进它请用 idea_transition 或补充证据；"
                        "确有不同打法请换一个可区分的验证方式再声明。",
                    ),
                    review_of=(f"idea:{dedupe_of}",),
                )
            if candidate is not None and review_threshold <= similarity_score < reject_threshold:
                lineage = f"idea:{candidate['id']}"
                parents.append(lineage)
                dedupe_of = str(candidate["id"])

        patch = self._contract_patch(contract, deps, clean_asset, parents)
        if idea_id:
            existing = await self.repos.ideas.get(idea_id)
            if existing is None:
                raise IdeaTransitionError(f"idea 不存在：{idea_id}")
            if patch:
                existing = await self.repos.ideas.update_meta(idea_id, patch) or existing
            if clean_asset:
                await self._index_asset(challenge_id, clean_asset, str(existing["id"]))
            return UpsertResult(
                idea=existing, created=False, missing_fields=missing, dedupe_of=dedupe_of
            )

        found = await self.repos.ideas.find_by_text(challenge_id, clean)
        # 同文本但**锚在不同入口**不算重复：否则覆盖 asset 会让"换个入口就不算新方向"，
        # 直接丢掉一条真实可打的路线。
        if found is not None and not _asset_compatible(
            clean_asset, str((found.get("meta") or {}).get("asset") or "")
        ):
            found = None
        if found is not None:
            updated = await self.repos.ideas.update_meta(str(found["id"]), patch) or found
            if clean_asset:
                await self._index_asset(challenge_id, clean_asset, str(found["id"]))
            return UpsertResult(idea=updated, created=False, missing_fields=missing)

        idea = await self.repos.ideas.create(
            challenge_id=challenge_id,
            text=clean,
            created_by=created_by or "agent",
            meta=patch,
        )
        if clean_asset:
            await self._index_asset(challenge_id, clean_asset, str(idea["id"]))
        return UpsertResult(
            idea=idea,
            created=True,
            dedupe_of=dedupe_of,
            similarity=round(similarity_score, 3),
            missing_fields=missing,
            review_of=tuple(p for p in parents if p.startswith("idea:")),
        )

    @staticmethod
    def _contract_patch(
        contract: dict[str, str],
        deps: list[str],
        asset: str,
        parents: list[str],
    ) -> dict[str, Any]:
        patch: dict[str, Any] = {}
        for name, value in contract.items():
            if value:
                patch[name] = value
        if deps:
            patch["depends_on"] = deps
        if asset:
            patch["asset"] = asset
        unique_parents = [p for p in dict.fromkeys(parents) if p]
        if unique_parents:
            patch["parent_ids"] = unique_parents[:8]
        return patch

    async def _most_similar(self, challenge_id: str, text: str) -> tuple[dict[str, Any] | None, float]:
        """在"未收敛 + 最近终止"的方向里找最像的一条（确定性、无 LLM）。"""
        from ..observer.detector import similarity

        try:
            rows = await self.repos.ideas.list(challenge_id, limit=200)
        except Exception:  # noqa: BLE001 - 判重失败不阻塞声明
            return None, 0.0
        best: dict[str, Any] | None = None
        best_score = 0.0
        for row in rows:
            score = similarity(text, str(row.get("text") or ""))
            if score > best_score:
                best, best_score = row, score
        return best, best_score

    @staticmethod
    def _attempt_patch(
        target: IdeaStatus,
        meta: dict[str, Any],
        evidence_summary: str,
    ) -> dict[str, Any]:
        """v12：按目标状态推导 meta 更新（attempt / last_outcome）。

        - 首次进入 ``testing``（从 pending）：``attempt`` 至少为 1；
        - 从可重派状态回到 ``testing``：``attempt += 1``（真实的"第几次尝试"）；
        - 收敛到终态/可重派态：记录 ``last_outcome`` 与一句话摘要（供交接包与统计使用）。
        """
        patch: dict[str, Any] = {}
        attempt = int(meta.get("attempt") or 0)
        if target is IdeaStatus.TESTING:
            # 已试过（attempt>0，含租约过期被退回 pending 的技术性回退）就累加
            patch["attempt"] = attempt + 1 if attempt > 0 else 1
        if target in RETRYABLE_STATUSES or target in {IdeaStatus.FAILED, IdeaStatus.VERIFIED}:
            patch["last_outcome"] = target.value
            summary = " ".join((evidence_summary or "").split())[:300]
            patch["last_outcome_summary"] = summary
        return patch

    # ------------------------------------------------------------------
    async def transition(
        self,
        challenge_id: str,
        idea_id: str,
        status: str | IdeaStatus,
        *,
        evidence_summary: str = "",
        actor: str = "agent",
        solver_run_id: str | None = None,
        allow_privileged_source: bool = False,
    ) -> TransitionResult:
        """执行一次状态转换，并按需联动写入 Memory。"""
        target = coerce_status(status)
        idea = await self.repos.ideas.get(idea_id)
        if idea is None or idea.get("challengeId") != challenge_id:
            raise IdeaTransitionError(f"idea 不存在或不属于当前题目：{idea_id}")

        current = coerce_status(idea["status"])
        if current == target:
            # 幂等：同状态重复调用不算错误，但明确告知（避免模型误以为写入失败）
            return TransitionResult(idea=idea, from_status=current, to_status=target, notes=["状态未变化"])
        if target not in ALLOWED_TRANSITIONS[current]:
            allowed = (
                "/".join(sorted(s.value for s in ALLOWED_TRANSITIONS[current])) or "（终态，无可用转换）"
            )
            raise IdeaTransitionError(
                f"非法状态转换：{current.value} → {target.value}（当前状态允许：{allowed}）"
            )

        claimed_by = idea.get("claimedBy") or solver_run_id
        if target in REQUIRES_CLAIM and not claimed_by:
            raise IdeaTransitionError(
                "转换到 testing 前必须先认领该 Idea（缺少认领者 solver_run）。"
                "请由 Dispatcher 派发（blackboard 模式）或先由主代理认领。"
            )

        updated = await self.repos.ideas.update_status(
            idea_id, target.value, claimed_by=claimed_by, touch_transition=True
        )
        assert updated is not None
        result = TransitionResult(idea=updated, from_status=current, to_status=target)

        # v12：重派计数与上次结局（供 Policy 判定"还能不能再试"）
        meta_patch = self._attempt_patch(target, idea.get("meta") or {}, evidence_summary)
        if meta_patch:
            refreshed = await self.repos.ideas.update_meta(idea_id, meta_patch)
            if refreshed is not None:
                result.idea = refreshed
                updated = refreshed

        kind = AUTO_MEMORY_KIND.get(target)
        # 归因给"实际执行转换的运行"（有 run_id 用 run_id，否则退化到认领者）：
        # 这样收尾阶段写入的 Memory 也能被 SolverRun 统计到（失败即产出的判定依据）
        author_run = solver_run_id or claimed_by
        if kind is not None:
            summary = (evidence_summary or updated["text"]).strip()
            if target is IdeaStatus.FAILED and not evidence_summary.strip():
                summary = f"方向未走通：{updated['text']}"
            memory = await self.memories.write(
                challenge_id,
                kind,
                summary,
                body=(
                    f"idea_id={idea_id}\n"
                    f"状态：{current.value} → {target.value}\n"
                    f"假设：{updated['text']}\n"
                    f"证据/说明：{evidence_summary.strip() or '(未提供)'}"
                ),
                source="agent",
                solver_run_id=author_run,
                actor=actor,
                allow_privileged_source=allow_privileged_source,
            )
            result.memory = memory
            result.notes.append(f"已联动写入 {kind.value} Memory：{memory['summary']}")
        return result

    # ------------------------------------------------------------------
    async def open_ideas(self, challenge_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """未收敛的 Idea（pending + testing），供 Dispatcher/渲染器使用。"""
        return await self.repos.ideas.list(
            challenge_id, statuses=[IdeaStatus.PENDING.value, IdeaStatus.TESTING.value], limit=limit
        )

    async def retryable_ideas(self, challenge_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """v12：可重派的 Idea（exhausted / blocked / stopped）。

        与 :meth:`open_ideas` 分开：这些方向**不是**"待办"，而是"这次没探成、还值得再试"，
        由 Policy 的 R6a/R6b 决定是否真的重派（受 attempt 预算与退避窗约束）。
        """
        return await self.repos.ideas.list(
            challenge_id, statuses=[s.value for s in RETRYABLE_STATUSES], limit=limit
        )

    async def counts(self, challenge_id: str) -> dict[str, int]:
        return await self.repos.ideas.count_by_status(challenge_id)

    async def age_seconds(self, idea: dict[str, Any]) -> float:
        """Idea 自最近一次状态变化以来的秒数。"""
        from .clock import seconds_since

        return seconds_since(idea.get("lastTransitionAt") or idea.get("createdAt"))

    def stamp(self) -> str:
        return now_iso()
