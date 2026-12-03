"""v17：离线评估指标（把机制收益从"推定"变成"可测"）。

验收：
1. 结局分布、方向成功率、掐断回收率、提前终止嫌疑四个口径计算正确；
2. `attempt ≥ 2` 才计为"掐断后恢复"（首次就走通不算回收）；
3. token/耗时按会话→题目正确归因；
4. Markdown 报告包含口径说明（避免读者按错的语义解读数字）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from ctfagent.evaluation import EARLY_STOP_DIRECTION_LIMIT, collect_metrics, render_markdown
from ctfagent.models.types import Usage
from ctfagent.state.ideas import IdeaService
from ctfagent.storage.db import Database
from ctfagent.storage.repos import Repos

pytestmark = pytest.mark.asyncio


async def _db(tmp_path: Path) -> tuple[Database, Repos]:
    database = Database(str(tmp_path / "eval.db"))
    await database.connect()
    return database, Repos(database)


async def _conversation(repos: Repos, challenge_id: str, conv_id: str) -> None:
    now = time.time()
    await repos.db.execute(
        "INSERT INTO conversations(id, title, challenge_id, agent_id, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?)",
        (conv_id, "t", challenge_id, "ctf-agent", now, now),
    )


async def _idea(repos: Repos, challenge_id: str, text: str, *, status: str, attempts: int = 1):
    """构造一条指定终态、指定 attempt 次数的 Idea。"""
    service = IdeaService(repos)
    idea, _ = await service.upsert(challenge_id, text)
    idea_id = str(idea["id"])
    await service.transition(challenge_id, idea_id, "testing", actor="system", solver_run_id="s1")
    if status == "verified" and attempts >= 2:
        # 先掐断一次（attempt +1），再重派并走通
        await service.transition(
            challenge_id, idea_id, "exhausted", evidence_summary="预算掐断", actor="system",
            solver_run_id="s1",
        )
        await service.transition(challenge_id, idea_id, "testing", actor="system", solver_run_id="s2")
    if status == "verified":
        await service.transition(
            challenge_id, idea_id, "verified", evidence_summary="走通", actor="system",
            solver_run_id="s2",
        )
    elif status == "exhausted":
        await service.transition(
            challenge_id, idea_id, "exhausted", evidence_summary="预算掐断", actor="system",
            solver_run_id="s1",
        )
    elif status == "failed":
        await service.transition(
            challenge_id, idea_id, "failed", evidence_summary="此路不通", actor="system",
            solver_run_id="s1",
        )
    return idea_id


async def _session(repos: Repos, challenge_id: str, verdict: str) -> None:
    await repos.challenge_sessions.upsert(
        challenge_id,
        status="terminated",
        verdict=verdict,
        reason="test",
        spawned_solvers=1,
    )


async def test_metrics_end_to_end(tmp_path: Path) -> None:
    database, repos = await _db(tmp_path)
    try:
        # 题 A：成功，3 个方向（2 成功其中 1 个是掐断后恢复，1 失败）
        a = await repos.challenges.upsert({"name": "A 题", "category": "web", "target": "http://a/"})
        aid = str(a["id"])
        await _conversation(repos, aid, "conv_a")
        await _idea(repos, aid, "方向 A1", status="verified", attempts=1)
        await _idea(repos, aid, "方向 A2", status="verified", attempts=2)  # 掐断后恢复
        await _idea(repos, aid, "方向 A3", status="failed")
        await _session(repos, aid, "TERMINATE_SUCCESS")

        run_a = await repos.runs.create(conversation_id="conv_a")
        await repos.runs.finish(
            str(run_a["id"]), status="completed", usage=Usage(prompt_tokens=600, completion_tokens=400, model_calls=5)
        )
        solver_a = await repos.solver_runs.create(challenge_id=aid, task_type="explore")
        await repos.solver_runs.finish(str(solver_a["id"]), status="done", outcome="done")

        # 题 B：枯竭，只探过 1 个方向且没成功 → 提前终止嫌疑
        b = await repos.challenges.upsert({"name": "B 题", "category": "pwn", "target": "http://b/"})
        bid = str(b["id"])
        await _idea(repos, bid, "方向 B1", status="failed")
        await _session(repos, bid, "TERMINATE_EXHAUSTED")
        solver_b = await repos.solver_runs.create(challenge_id=bid, task_type="explore")
        await repos.solver_runs.finish(str(solver_b["id"]), status="failed")

        metrics = await collect_metrics(repos)
        totals = metrics["totals"]

        assert totals["challenges"] == 2
        assert totals["finished"] == 2
        assert totals["success"] == 1
        assert totals["exhausted_verdicts"] == 1
        # 方向：A 的 3 条 + B 的 1 条；成功 2 条
        assert totals["directions"] == 4
        assert totals["verified"] == 2
        assert totals["verified_rate"] == pytest.approx(0.5)
        # 掐断：A2 是 exhausted 过且 attempt≥2 的 verified
        assert totals["exhausted_directions"] == 1
        assert totals["reclaimed"] == 1
        assert totals["reclaim_rate"] == pytest.approx(1.0)
        assert totals["early_stop_suspect"] == 1
        # token 只算在 A 上
        assert totals["tokens"] == 1000
        assert totals["tokens_avg"] == pytest.approx(500.0)  # 1000 / 2 已结束题

        by_id = {item["id"]: item for item in metrics["challenges"]}
        assert by_id[aid]["verdict"] == "TERMINATE_SUCCESS"
        assert by_id[aid]["early_stop_suspect"] is False
        assert by_id[bid]["early_stop_suspect"] is True
    finally:
        await database.close()


async def test_success_first_try_is_not_counted_as_reclaim(tmp_path: Path) -> None:
    database, repos = await _db(tmp_path)
    try:
        c = await repos.challenges.upsert({"name": "C 题", "target": "http://c/"})
        cid = str(c["id"])
        await _idea(repos, cid, "一次成功", status="verified", attempts=1)
        await _session(repos, cid, "TERMINATE_SUCCESS")

        totals = (await collect_metrics(repos))["totals"]
        assert totals["verified"] == 1
        assert totals["reclaimed"] == 0
        assert totals["exhausted_directions"] == 0
        assert totals["reclaim_rate"] == 0.0
    finally:
        await database.close()


async def test_empty_database_does_not_crash(tmp_path: Path) -> None:
    database, repos = await _db(tmp_path)
    try:
        metrics = await collect_metrics(repos)
        assert metrics["challenges"] == []
        assert metrics["totals"]["challenges"] == 0
        assert metrics["totals"]["verified_rate"] == 0.0
        report = render_markdown(metrics)
        assert "解题引擎评估报告" in report
    finally:
        await database.close()


async def test_report_contains_semantics(tmp_path: Path) -> None:
    database, repos = await _db(tmp_path)
    try:
        c = await repos.challenges.upsert({"name": "D 题", "target": "http://d/"})
        cid = str(c["id"])
        await _idea(repos, cid, "方向 D1", status="failed")
        await _session(repos, cid, "TERMINATE_EXHAUSTED")

        report = render_markdown(await collect_metrics(repos))
        assert "提前终止嫌疑" in report
        assert "掐断回收率" in report
        assert "口径说明" in report
        assert "D 题" in report
        # 报告必须自解释：读者不该凭直觉解读"回收率"
        assert "attempt" in report
    finally:
        await database.close()


async def test_json_serializable(tmp_path: Path) -> None:
    database, repos = await _db(tmp_path)
    try:
        metrics = await collect_metrics(repos)
        text = json.dumps(metrics, ensure_ascii=False)
        assert json.loads(text)["totals"]["challenges"] == 0
    finally:
        await database.close()


async def test_early_stop_threshold_constant() -> None:
    assert EARLY_STOP_DIRECTION_LIMIT == 2
