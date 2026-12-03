"""v2 账本内置工具：``idea_upsert`` / ``idea_transition`` / ``memory_write`` / ``blackboard_query``。

这四个工具是"状态即协调"的落点：Idea（方向假设）与 Memory（已确认事实）分离，
让外置 Dispatcher 能仅凭账本做出调度决策，而模型只负责执行被派发的方向。

设计约束（与 §3.3 对应）：
- ``idea_transition`` 走状态机校验（``pending→testing→{verified|failed|skipped}``，``testing`` 需先认领）；
- 转 ``verified`` / ``failed`` 时由状态机**自动联动**写一条 ``fact`` / ``failure`` Memory，防漏记；
- ``failure`` / ``hint`` 的 ``source`` 不允许 agent 伪造（``hint`` 只能由人类/系统通道写入）；
- 全部为纯本地 DB 写入（无子进程、无网络），因此可安全加入 HITL 免审白名单。
"""

from __future__ import annotations

import logging
from typing import Any

from ...models.types import ToolOutcome
from ...state.ideas import IdeaService, IdeaTransitionError
from ...state.memory import (
    CONFIDENCE_INFERRED,
    CONFIDENCE_OBSERVED,
    MemoryService,
    MemoryWriteError,
    coerce_confidence,
)
from ..context import ToolContext
from ..guard import soft_failure, wrap_exception

logger = logging.getLogger(__name__)


def _wake_ledger(ctx: ToolContext, reason: str) -> None:
    """v14：账本有新结论时唤醒控制回路（可选钩子；未注入时静默跳过）。

    只在"新结论"上触发：``fact``/``evidence`` 写回与 ``verified`` 迁移都可能让
    某条 Idea 的 ``fact:<关键词>`` 依赖就绪，早一轮派发就能省下一整段等待。
    失败/note 之类不触发——它们不改变"哪些方向可派发"。
    """
    hook = ctx.service("ledger_wake") if hasattr(ctx, "service") else None
    if hook is None:
        return
    try:
        hook(reason)
    except Exception:  # noqa: BLE001 - 唤醒失败绝不影响写入本身
        logger.debug("账本唤醒钩子失败：%s", reason, exc_info=True)


def _challenge_id(ctx: ToolContext) -> str:
    return str(ctx.challenge_id or "").strip()


def _missing_challenge(tool: str) -> ToolOutcome:
    return ToolOutcome.error(
        soft_failure(
            "当前运行没有题目上下文（challenge_id），无法使用挑战级账本。",
            tool=tool,
            hint="账本用于挑战会话；单轮问答请改用 blackboard_upsert（对话级黑板）。",
        )
    )


async def idea_upsert(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    """声明一个新方向（同文本去重）。"""
    challenge_id = _challenge_id(ctx)
    if not challenge_id:
        return _missing_challenge("idea_upsert")
    text = str(args.get("text") or "").strip()
    if not text:
        return ToolOutcome.error(
            soft_failure(
                "缺少 text 参数：必须是一句**可验证**的假设/方向。",
                tool="idea_upsert",
                hint="例如「/login 的 u 参数存在字符串拼接注入，可用 ' OR 1=1-- 验证」。",
            )
        )
    idea_id = str(args.get("idea_id") or "").strip() or None
    # v11：前置依赖（idea:/todo:/fact:）与资产锚点（目标端点/主机/文件）
    depends_on = args.get("depends_on") or args.get("dependsOn") or []
    asset = str(args.get("asset") or "").strip()
    # v12：意图契约（假设 / 验证方式 / 成立判据 / 血缘）
    hypothesis = str(args.get("hypothesis") or "").strip()
    verify_method = str(args.get("verify_method") or args.get("verifyMethod") or "").strip()
    expected_evidence = str(
        args.get("expected_evidence") or args.get("expectedEvidence") or ""
    ).strip()
    raw_parents = args.get("parent_ids") or args.get("parentIds") or []
    if isinstance(raw_parents, str):
        raw_parents = [raw_parents]
    parent_ids = [str(x).strip() for x in raw_parents if str(x).strip()][:8]
    # M2：因果边——该方向从哪些事实推来（可选；最多 8 条，不存在的忽略）
    raw_from = args.get("from") or []
    if isinstance(raw_from, str):
        raw_from = [raw_from]
    from_ids = [str(x).strip() for x in raw_from if str(x).strip()][:8]
    contract_on = bool(getattr(ctx.config.state_v2, "intent_contract", True))
    try:
        outcome = await IdeaService(ctx.repos).upsert_contract(
            challenge_id,
            text,
            idea_id=idea_id,
            created_by=ctx.agent_id or "agent",
            depends_on=depends_on,
            asset=asset,
            hypothesis=hypothesis,
            verify_method=verify_method,
            expected_evidence=expected_evidence,
            parent_ids=parent_ids,
            strict=contract_on
            and bool(getattr(ctx.config.state_v2, "intent_contract_strict", True)),
            dedupe=contract_on,
            reject_threshold=float(getattr(ctx.config.state_v2, "dedupe_threshold", 0.85) or 0.85),
            review_threshold=float(
                getattr(ctx.config.state_v2, "dedupe_review_threshold", 0.6) or 0.6
            ),
        )
    except IdeaTransitionError as exc:
        return ToolOutcome.error(soft_failure(str(exc), tool="idea_upsert"))
    except Exception as exc:  # noqa: BLE001 - 软失败：账本写入失败不能中断循环
        return ToolOutcome.error(wrap_exception(exc, tool="idea_upsert"))

    idea, created = outcome.idea, outcome.created

    # M2：写入因果边（不存在的来源忽略，不阻断创建）
    linked: list[str] = []
    missing: list[str] = []
    if from_ids:
        for memory_id in from_ids:
            try:
                if await ctx.repos.memories.get(memory_id):
                    linked.append(memory_id)
                else:
                    missing.append(memory_id)
            except Exception:  # noqa: BLE001 - 校验失败按缺失处理
                missing.append(memory_id)
        if linked:
            try:
                await ctx.repos.ideas.add_sources(idea["id"], challenge_id, linked)
            except Exception:  # noqa: BLE001 - 边写入失败不影响 Idea 本体
                logger.debug("idea_sources 写入失败", exc_info=True)

    verb = "已声明" if created else "已存在（去重命中）"
    await ctx.notify(
        "progress",
        {
            "stage": "idea",
            "message": f"{verb} Idea：{idea['text'][:60]}",
            "ideaId": idea["id"],
            "tool": "idea_upsert",
            "dedupeOf": outcome.dedupe_of,
            "similarity": outcome.similarity,
        },
    )
    lines = [
        f"{verb} Idea `{idea['id']}`（status={idea['status']}）。",
        f"- 假设：{idea['text']}",
    ]
    if linked:
        lines.append(f"- 来源事实：{' + '.join(linked)}")
    if missing:
        lines.append(f"- 注意：以下来源不存在，已忽略：{', '.join(missing)}")
    for warning in outcome.warnings:
        lines.append(f"- 去重提示：{warning}")
    if outcome.missing_fields:
        lines.append(
            "- 契约缺字段："
            + "、".join(outcome.missing_fields)
            + "（补全会让去重更准、续派时更能接上进度；用 idea_upsert 带 idea_id 补充即可）"
        )
    idea_meta = idea.get("meta") or {}
    if idea_meta.get("depends_on"):
        lines.append(f"- 前置依赖：{', '.join(idea_meta['depends_on'])}（全部满足后才会被派发）")
    if idea_meta.get("asset"):
        lines.append(f"- 资产锚点：{idea_meta['asset']}")
    if not created:
        lines.append(
            "下一步：**不要再重复声明同一方向**——要么用 idea_transition 推进它，"
            "要么换一个可区分的验证方式再声明。"
        )
    else:
        lines.append(
            "下一步：由 Dispatcher 认领后转 testing；若你已在本轮认领，直接 idea_transition(status=testing)。"
        )
    return ToolOutcome.ok("\n".join(lines))


async def _inferred_only_blocker(ctx: ToolContext, challenge_id: str, idea_id: str) -> str | None:
    """v12：只有推断、没有任何观测证据时，不允许把方向判成 verified。

    为什么卡这一条：长 run 后段模型会基于"看起来很对的推断"继续往下走，最后产出一个
    漂亮的假结论。账本里把 observed / inferred 分开记之后，这里就是最后一道闸门——
    只有 inferred 支撑的 verified 一律拒绝，让它要么补一条 observed 事实，要么老实判 failed。
    """
    try:
        sources = await ctx.repos.ideas.sources_of(challenge_id, [idea_id])
        refs = list(sources.get(idea_id) or [])
        facts: list[dict[str, Any]] = []
        for ref in refs:
            memory = await ctx.repos.memories.get(ref)
            if memory is not None:
                facts.append(memory)
        if ctx.run_id:
            for memory in await ctx.repos.memories.recent_for_solver(ctx.run_id, limit=20):
                if str(memory.get("kind") or "") in ("fact", "evidence"):
                    facts.append(memory)
    except Exception:  # noqa: BLE001 - 校验失败不阻塞状态机（宁可放行也不误伤）
        logger.debug("verified 证据校验失败", exc_info=True)
        return None
    if not facts:
        return None  # 没有可核对的记录 ⇒ 不额外加码（evidence_summary 已经必填）
    if any(coerce_confidence(m.get("confidence")) != CONFIDENCE_INFERRED for m in facts):
        return None
    return (
        "当前方向只有 inferred（推断）结论，没有任何 observed（实际观测）证据，不能判 verified。"
        "请二选一：① 补一条带 evidence 的 observed fact（命令 + 关键输出）后再转 verified；"
        "② 如果确实没验证成功，改判 failed / exhausted 并写清已排除的路径。"
    )


async def idea_transition(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    """推进 Idea 状态（verified/failed 时自动联动写 Memory）。"""
    challenge_id = _challenge_id(ctx)
    if not challenge_id:
        return _missing_challenge("idea_transition")
    idea_id = str(args.get("idea_id") or "").strip()
    status = str(args.get("status") or "").strip()
    evidence = str(args.get("evidence_summary") or "").strip()
    if not idea_id or not status:
        return ToolOutcome.error(
            soft_failure(
                "缺少 idea_id 或 status 参数",
                tool="idea_transition",
                hint="status ∈ testing/verified/failed/exhausted/blocked/stopped/skipped",
            )
        )
    if status.lower() in {"verified", "failed"} and not evidence:
        return ToolOutcome.error(
            soft_failure(
                f"转为 {status} 必须提供 evidence_summary（写清如何验证/为何走不通）。",
                tool="idea_transition",
                hint="verified 举例：`/admin 返回 flag{...}，与题目格式一致`；failed 举例：`/backup/ 返回 404，目录不存在`。",
            )
        )
    if status.lower() == "verified":
        blocker = await _inferred_only_blocker(ctx, challenge_id, idea_id)
        if blocker is not None:
            return ToolOutcome.error(
                soft_failure(blocker, tool="idea_transition", hint="推断不等于验证：先看到，再声称。")
            )
    try:
        result = await IdeaService(ctx.repos).transition(
            challenge_id,
            idea_id,
            status,
            evidence_summary=evidence,
            actor=ctx.agent_id or "agent",
            solver_run_id=ctx.run_id or ctx.agent_id or None,
        )
    except IdeaTransitionError as exc:
        counts = await ctx.repos.ideas.count_by_status(challenge_id)
        return ToolOutcome.error(
            soft_failure(
                str(exc),
                tool="idea_transition",
                hint=f"当前账本状态统计：{counts}。可先 blackboard_query 查看所有 Idea。",
            )
        )
    except Exception as exc:  # noqa: BLE001
        return ToolOutcome.error(wrap_exception(exc, tool="idea_transition"))

    # v2-M4：把状态迁移也发成独立事件（前端状态板据此渲染 transition 历史）
    transition_payload = {
        "challengeId": challenge_id,
        "ideaId": idea_id,
        "from": result.from_status.value,
        "to": result.to_status.value,
        "by": ctx.run_id or ctx.agent_id or "agent",
        "text": result.idea.get("text", ""),
        "memoryId": (result.memory or {}).get("id"),
    }
    if result.to_status.value == "verified":
        _wake_ledger(ctx, "idea:verified")
    try:
        from ...events import EventType

        await ctx.notify(EventType.IDEA_TRANSITION, transition_payload)
    except Exception:  # noqa: BLE001 - 事件失败不影响状态迁移
        logger.debug("idea_transition 事件发送失败", exc_info=True)
    await ctx.notify(
        "progress",
        {
            "stage": "idea",
            "message": f"Idea {result.from_status.value} → {result.to_status.value}",
            "ideaId": idea_id,
            "tool": "idea_transition",
        },
    )
    lines = [
        f"Idea `{idea_id}` 状态：{result.from_status.value} → {result.to_status.value}。",
        f"- 假设：{result.idea['text']}",
    ]
    if result.memory is not None:
        lines.append(f"- 已自动联动写入 Memory[{result.memory['kind']}]：{result.memory['summary']}")
    elif result.notes:
        lines.extend(f"- {n}" for n in result.notes)
    if result.to_status.value == "testing":
        lines.append("请在本任务内完成验证，并在结束前 idea_transition 收尾（verified/failed）。")
    return ToolOutcome.ok("\n".join(lines))


async def memory_write(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    """追加一条 Memory（不可改写历史条目）。"""
    challenge_id = _challenge_id(ctx)
    if not challenge_id:
        return _missing_challenge("memory_write")
    kind = str(args.get("kind") or "").strip()
    summary = str(args.get("summary") or "").strip()
    body = str(args.get("body") or "").strip()
    asset = str(args.get("asset") or "").strip()
    # v12 写回纪律：观测 vs 推断 + 一行证据（压缩时 pin 住）
    confidence = str(args.get("confidence") or "").strip() or CONFIDENCE_OBSERVED
    evidence = str(args.get("evidence") or "").strip()
    if not kind or not summary:
        return ToolOutcome.error(
            soft_failure(
                "缺少 kind 或 summary 参数。",
                tool="memory_write",
                hint="kind ∈ fact/evidence/failure/note（hint 只能由人类通道写入）；summary 一行写清「什么+在哪+如何验证」。",
            )
        )
    try:
        memory = await MemoryService(ctx.repos).write(
            challenge_id,
            kind,
            summary,
            body=body,
            # 模型永远以 agent 身份写入；human/system 是特权来源，必须走 API/系统通道
            source="agent",
            solver_run_id=ctx.run_id or None,
            actor=ctx.agent_id or "agent",
            asset=asset,
            confidence=confidence,
            evidence=evidence,
        )
    except MemoryWriteError as exc:
        return ToolOutcome.error(soft_failure(str(exc), tool="memory_write"))
    except Exception as exc:  # noqa: BLE001
        return ToolOutcome.error(wrap_exception(exc, tool="memory_write"))

    await ctx.notify(
        "progress",
        {
            "stage": "memory",
            "message": f"Memory[{memory['kind']}] {memory['summary'][:40]}",
            "tool": "memory_write",
        },
    )
    if memory["kind"] in ("fact", "evidence"):
        _wake_ledger(ctx, f"memory:{memory['kind']}")
    resolved_confidence = coerce_confidence(memory.get("confidence"))
    if resolved_confidence == CONFIDENCE_OBSERVED and not memory.get("evidence"):
        lead = "（提醒：这条结论标为 observed 但没有 evidence 行，压缩时无法被 pin 住，建议补上命令与关键输出）"
    elif resolved_confidence == CONFIDENCE_INFERRED:
        lead = "（这条是**推断**，不能单独支撑把 Idea 判成 verified；需要一条 observed 结论配合）"
    else:
        lead = ""
    lines = [
        f"已追加 Memory `{memory['id']}`（kind={memory['kind']}, source={memory['source']},"
        f" confidence={resolved_confidence}）。",
        f"- summary：{memory['summary']}",
        f"- body 长度：{len(memory['body'])} 字符（不占用上下文，需要时 blackboard_query 取回）",
    ]
    if memory.get("evidence"):
        lines.append(f"- evidence：{memory['evidence'][:160]}")
    if lead:
        lines.append(lead)
    return ToolOutcome.ok("\n".join(lines))


async def _resolve_project_id(explicit: str, ctx: ToolContext) -> str | None:
    """确定黑板查询的项目范围：显式参数 > ToolContext 注入 > 由当前会话反查。

    反查让"属于某项目的会话"默认即可跨项目检索；不属于任何项目的会话返回 ``None``，
    继续走原有单挑战路径，因此既有用例（无项目）的行为零改变。
    """
    if explicit:
        return explicit
    if ctx.project_id:
        return str(ctx.project_id)
    # 用黑板共享 scope 反查（子代理会话本身无项目归属，父会话可能有）
    conversation_id = str(ctx.facts_conversation_id or "").strip()
    if not conversation_id:
        return None
    try:
        conversation = await ctx.repos.conversations.get(conversation_id)
    except Exception:  # noqa: BLE001 - 反查失败按"无项目"处理，绝不能中断查询
        logger.debug("黑板项目反查失败 conversation=%s", conversation_id, exc_info=True)
        return None
    return (conversation or {}).get("projectId")


async def _project_blackboard(
    args: dict[str, Any],
    ctx: ToolContext,
    *,
    project_id: str,
    challenge_id: str,
    kinds: list[str],
    statuses: list[str] | None,
    limit: int,
    include_body: bool,
) -> ToolOutcome:
    """跨项目全部会话（即其引用的全部 challenge）查询 Idea + Memory（只读）。"""
    project = await ctx.repos.projects.get(project_id)
    if project is None:
        return ToolOutcome.error(
            soft_failure(
                f"项目不存在：{project_id}",
                tool="blackboard_query",
                hint="可用 GET /api/projects 列出全部项目，确认 project_id。",
            )
        )
    challenge_ids = await ctx.repos.projects.challenge_ids(project_id)
    if challenge_id and challenge_id not in challenge_ids:
        challenge_ids = [challenge_id, *challenge_ids]
    ideas = await ctx.repos.ideas.list_many(challenge_ids, statuses=statuses, limit=limit)
    memories = await ctx.repos.memories.list_many(challenge_ids, kinds=kinds or None, limit=limit)
    if not ideas and not memories:
        return ToolOutcome.ok(
            f"项目 `{project_id}`（{project['name']}）的账本为空：其全部会话尚未沉淀 Idea/Memory。"
        )
    lines = [
        f"# 项目账本（project={project_id}「{project['name']}」，跨 {len(challenge_ids)} 个挑战）",
        "",
        f"## Ideas（{len(ideas)} 条）",
    ]
    if ideas:
        lines += [
            f"- `{i['id']}` [challenge={i.get('challengeId')}] [{i['status']}] {i['text']}"
            + (f"（认领者 {i['claimedBy']}）" if i.get("claimedBy") else "")
            for i in ideas
        ]
    else:
        lines.append(f"- （无匹配；status 过滤={args.get('status')}）")
    lines += ["", f"## Memories（{len(memories)} 条）"]
    if memories:
        for m in memories:
            lines.append(
                f"- `{m['id']}` [challenge={m.get('challengeId')}] [{m['kind']}/{m['source']}] {m['summary']}"
            )
            if include_body and m.get("body"):
                lines.append(f"  ```\n  {m['body'][:1500]}\n  ```")
    else:
        lines.append(f"- （无匹配；kinds 过滤={kinds}）")
    lines += ["", "提示：项目查询跨该项目全部会话；需要完整细节时加 include_body=true。"]
    return ToolOutcome.ok("\n".join(lines))


async def blackboard_query(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    """结构化查询账本（Idea + Memory）。

    默认查当前挑战；传 ``project_id``（或当前会话已归属某项目）时跨该项目全部会话检索。
    """
    challenge_id = _challenge_id(ctx)
    explicit_project = str(args.get("project_id") or "").strip()
    project_id = await _resolve_project_id(explicit_project, ctx)
    if not challenge_id and not project_id:
        return _missing_challenge("blackboard_query")
    kinds_raw = args.get("kinds") or []
    if isinstance(kinds_raw, str):
        kinds = [k.strip() for k in kinds_raw.split(",") if k.strip()]
    else:
        kinds = [str(k).strip() for k in kinds_raw if str(k).strip()]
    status_raw = args.get("status")
    statuses = [str(status_raw).strip()] if status_raw else None
    limit = int(args.get("limit") or 20)
    include_body = bool(args.get("include_body") or False)

    if project_id:
        return await _project_blackboard(
            args,
            ctx,
            project_id=project_id,
            challenge_id=challenge_id,
            kinds=kinds,
            statuses=statuses,
            limit=limit,
            include_body=include_body,
        )

    ideas = await ctx.repos.ideas.list(challenge_id, statuses=statuses, limit=limit)
    memories = await MemoryService(ctx.repos).query(challenge_id, kinds=kinds or None, limit=limit)

    if not ideas and not memories:
        return ToolOutcome.ok(
            "账本为空。请先 idea_upsert 声明方向，并用 memory_write 记录已确认的事实/已排除的路径。"
        )
    lines = [f"# 挑战账本（challenge={challenge_id}）", "", f"## Ideas（{len(ideas)} 条）"]
    if ideas:
        lines += [
            f"- `{i['id']}` [{i['status']}] {i['text']}"
            + (f"（认领者 {i['claimedBy']}）" if i.get("claimedBy") else "")
            for i in ideas
        ]
    else:
        lines.append(f"- （无匹配；status 过滤={status_raw}）")
    lines += ["", f"## Memories（{len(memories)} 条）"]
    if memories:
        for m in memories:
            lines.append(f"- `{m['id']}` [{m['kind']}/{m['source']}] {m['summary']}")
            if include_body and m.get("body"):
                lines.append(f"  ```\n  {m['body'][:1500]}\n  ```")
    else:
        lines.append(f"- （无匹配；kinds 过滤={kinds}）")
    lines += ["", "提示：body 默认不返回；需要完整细节时加 include_body=true 或按 id 精查。"]
    return ToolOutcome.ok("\n".join(lines))


# ---------------------------------------------------------------------------
# v11：ARTEX 三机制落地工具（控制面仍由 Dispatcher/Policy 确定性决策）
# ---------------------------------------------------------------------------
async def trace_note(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    """记录一条过程痕迹（未升级为 fact 的观察，其他 Solver 可检索复用）。"""
    challenge_id = _challenge_id(ctx)
    if not challenge_id:
        return _missing_challenge("trace_note")
    summary = str(args.get("summary") or "").strip()
    if not summary:
        return ToolOutcome.error(
            soft_failure(
                "缺少 summary：过程痕迹必须写清「观察到什么 + 在哪 + 如何复现」。",
                tool="trace_note",
                hint="trace 是过程线索，不会自动成为 fact；确认后仍要用 memory_write 写 fact。",
            )
        )
    kind = str(args.get("kind") or "observation").strip().lower()
    detail = str(args.get("detail") or "").strip()
    asset = str(args.get("asset") or "").strip()
    try:
        trace = await ctx.repos.solver_traces.append(
            challenge_id=challenge_id,
            solver_run_id=str(ctx.run_id or ctx.agent_id or "agent"),
            kind=kind,
            summary=summary,
            detail=detail,
            asset=asset,
        )
        if asset:
            await ctx.repos.asset_index.record(challenge_id, asset, "trace", str(trace["id"]))
    except Exception as exc:  # noqa: BLE001
        return ToolOutcome.error(wrap_exception(exc, tool="trace_note"))
    return ToolOutcome.ok(
        f"已记录过程痕迹 `{trace['id']}`（kind={trace['kind']}）。\n"
        f"- summary：{trace['summary']}\n"
        "- 其他 Solver 可用 trace_search 检索；确认后请用 memory_write 升级为 fact。"
    )


async def trace_search(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    """检索其他 Solver 的过程痕迹（默认排除自己，避免重复侦察）。"""
    challenge_id = _challenge_id(ctx)
    if not challenge_id:
        return _missing_challenge("trace_search")
    query = str(args.get("query") or "").strip()
    asset = str(args.get("asset") or "").strip()
    limit = max(1, min(20, int(args.get("limit") or 8)))
    include_self = bool(args.get("include_self") or False)
    try:
        traces = await ctx.repos.solver_traces.search(
            challenge_id,
            query=query,
            asset=asset,
            exclude_solver_run_id="" if include_self else str(ctx.run_id or ""),
            limit=limit,
        )
    except Exception as exc:  # noqa: BLE001
        return ToolOutcome.error(wrap_exception(exc, tool="trace_search"))
    if not traces:
        return ToolOutcome.ok("没有匹配的过程痕迹。可改用更宽泛的 query，或先 trace_note 留下自己的观察。")
    lines = [f"找到 {len(traces)} 条过程痕迹（仅当前题目）："]
    for trace in traces:
        lines.append(
            f"- `{trace['id']}` [{trace['kind']}] {trace['summary']}"
            + (f" [asset={trace['asset']}]" if trace.get("asset") else "")
            + f" (by {trace.get('solverRunId') or 'unknown'})"
        )
        if trace.get("detail"):
            lines.append(f"  ```\n  {trace['detail'][:1200]}\n  ```")
    lines.append("注意：过程痕迹尚未经确认；验证后请用 memory_write 升级为 fact。")
    return ToolOutcome.ok("\n".join(lines))


async def todo_upsert(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    """写入/更新按题持久的 todo 节点（跨 Solver 会话共享，参与确定性依赖判定）。"""
    challenge_id = _challenge_id(ctx)
    if not challenge_id:
        return _missing_challenge("todo_upsert")
    content = str(args.get("content") or "").strip()
    if not content:
        return ToolOutcome.error(soft_failure("缺少 content：todo 必须写清可完成的一步。", tool="todo_upsert"))
    from ...state.ideas import normalize_dependencies

    todo_id = str(args.get("id") or "").strip() or None
    status = str(args.get("status") or "pending").strip().lower()
    deps = normalize_dependencies(args.get("depends_on") or args.get("dependsOn") or [])
    asset = str(args.get("asset") or "").strip()
    idea_id = str(args.get("idea_id") or "").strip()
    try:
        todo = await ctx.repos.challenge_todos.upsert(
            challenge_id=challenge_id,
            content=content,
            todo_id=todo_id,
            status=status,
            depends_on=deps,
            asset=asset,
            idea_id=idea_id,
        )
        if asset:
            await ctx.repos.asset_index.record(challenge_id, asset, "todo", str(todo["id"]))
    except Exception as exc:  # noqa: BLE001
        return ToolOutcome.error(wrap_exception(exc, tool="todo_upsert"))
    return ToolOutcome.ok(
        f"已写入持久 todo `{todo['id']}`（{todo['status']}，第 {todo['position'] + 1} 步）。\n"
        f"- 内容：{todo['content']}\n"
        + (f"- 前置依赖：{', '.join(todo['dependsOn'])}\n" if todo["dependsOn"] else "")
        + ("提示：前置 todo 标记 completed 后，依赖它的 Idea 才可能被 Dispatcher 派发。")
    )


async def todo_query(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    """查看按题持久的 todo 链（含状态与依赖）。"""
    challenge_id = _challenge_id(ctx)
    if not challenge_id:
        return _missing_challenge("todo_query")
    status = str(args.get("status") or "").strip() or None
    limit = max(1, min(100, int(args.get("limit") or 30)))
    statuses = [status] if status else None
    try:
        todos = await ctx.repos.challenge_todos.list(challenge_id, statuses=statuses, limit=limit)
    except Exception as exc:  # noqa: BLE001
        return ToolOutcome.error(wrap_exception(exc, tool="todo_query"))
    if not todos:
        return ToolOutcome.ok("当前题目尚无持久 todo。可用 todo_upsert 建立按依赖排序的计划链。")
    lines = [f"# 持久 todo 链（challenge={challenge_id}，{len(todos)} 步）"]
    for todo in todos:
        lines.append(
            f"- `{todo['id']}` [{todo['status']}] {todo['content']}"
            + (f" ← {','.join(todo['dependsOn'])}" if todo["dependsOn"] else "")
            + (f" [asset={todo['asset']}]" if todo.get("asset") else "")
        )
    return ToolOutcome.ok("\n".join(lines))


async def coverage_query(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
    """查看目标资产覆盖度（哪些端点/主机已侦察、哪些仍未被触碰）。"""
    challenge_id = _challenge_id(ctx)
    if not challenge_id:
        return _missing_challenge("coverage_query")
    limit = max(1, min(50, int(args.get("limit") or 30)))
    try:
        rows = await ctx.repos.asset_index.coverage(challenge_id, limit=limit)
    except Exception as exc:  # noqa: BLE001
        return ToolOutcome.error(wrap_exception(exc, tool="coverage_query"))
    if not rows:
        return ToolOutcome.ok(
            "尚无资产锚点。给 idea_upsert / memory_write / trace_note 传 asset 参数即可建立覆盖度视图。"
        )
    label = {"verified": "已验证", "scouted": "已侦察", "unstaked": "仅声明"}
    lines = [f"# 资产覆盖度（challenge={challenge_id}，{len(rows)} 个资产）"]
    for row in rows:
        lines.append(
            f"- {row['asset']} [{label.get(row['status'], row['status'])}] "
            f"ideas={row['ideas']} todos={row['todos']} facts={row['factMemories']} traces={row['traces']}"
        )
    untouched = [r["asset"] for r in rows if r["status"] == "unstaked"]
    if untouched:
        lines.append("提示：以上「仅声明」资产尚未侦察/沉淀，优先安排而不是重复已覆盖的方向。")
    return ToolOutcome.ok("\n".join(lines))


__all__ = [
    "blackboard_query",
    "coverage_query",
    "idea_transition",
    "idea_upsert",
    "memory_write",
    "todo_query",
    "todo_upsert",
    "trace_note",
    "trace_search",
]
