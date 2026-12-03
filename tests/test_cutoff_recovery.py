"""掐断回收全链路（P0 验收）：预算掐断 → 结算兜底 → Idea 变 exhausted → 下一 tick 重派。

这条链路正是"明明还能救却提前判死"的根因，所以用一个最小但真实的装配来锁住它：
真实的 ``SolverRun`` + 真实 DB/Repos，只把 ``AgentRunner`` 换成脚本化 stub。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ctfagent.agent.loop import RunResult
from ctfagent.config import AppConfig
from ctfagent.orchestrator.policy import ChallengeSnapshot, IdeaView, Policy, SpawnExplore
from ctfagent.orchestrator.solver_pool import SolverRun, SolverSpec
from ctfagent.state.ideas import IdeaService
from ctfagent.storage.db import Database
from ctfagent.storage.repos import Repos

REPO_ROOT = Path(__file__).resolve().parents[1]


class _StubRunner:
    """脚本化 AgentRunner：按顺序返回预设的 RunResult（覆盖循环的对外契约）。"""

    def __init__(self, statuses: list[str]) -> None:
        self.statuses = list(statuses)
        self.calls: list[dict[str, Any]] = []

    async def run(self, message: str, **kwargs: Any) -> RunResult:
        self.calls.append({"message": message, **kwargs})
        status = self.statuses.pop(0) if self.statuses else "completed"
        return RunResult(
            run_id="run_stub",
            conversation_id=kwargs.get("conversation_id") or "conv_stub",
            agent_id=kwargs.get("agent_id") or "worker",
            trace_path=None,
            status=status,
            content="" if status != "completed" else "已完成",
        )


def _config(tmp_path: Path) -> AppConfig:
    config = AppConfig(db_path=str(tmp_path / "chain.db"), project_root=REPO_ROOT)
    return config.model_copy(
        update={
            "dispatcher": config.dispatcher.model_copy(update={"stability_window_seconds": 0}),
        }
    )


async def _setup(tmp_path: Path):
    config = _config(tmp_path)
    db = Database(config.database_path)
    await db.connect()
    repos = Repos(db)
    challenge = await repos.challenges.upsert(
        {"name": "掐断回收测试题", "target": "http://t/login", "category": "web"}
    )
    declared = await IdeaService(repos).upsert_contract(
        challenge["id"],
        "尝试 /login 的 u 参数字符串拼接注入",
        hypothesis="u 被拼进 SQL",
        verify_method="curl -d \"u=' OR 1=1--\"",
        expected_evidence="返回 200 且出现 welcome admin",
        asset="t/login",
    )
    return config, db, repos, challenge, declared.idea


async def test_budget_cut_becomes_exhausted_and_is_redispatched(tmp_path: Path) -> None:
    config, db, repos, challenge, idea = await _setup(tmp_path)
    try:
        # 真实链路里是 Dispatcher 先认领（testing + attempt=1），再启动 Solver
        await IdeaService(repos).transition(
            challenge["id"], idea["id"], "testing", solver_run_id="solver_cut1"
        )
        runner = _StubRunner(["exhausted", "completed"])
        run = SolverRun(
            spec=SolverSpec(
                challenge_id=challenge["id"],
                task_type="explore",
                idea_id=idea["id"],
                idea_text=idea["text"],
                handoff="【explore】验证这一条方向",
                # 含账本工具 → 启用两段式收尾
                tool_names=["idea_transition", "memory_write", "bash"],
                run_id="solver_cut1",
            ),
            config=config,
            repos=repos,
            runner=runner,  # type: ignore[arg-type]
            watch_interval_seconds=999,
        )
        result = await run.run()

        # 1) 运行状态：预算用尽 → timeout 域（而不是 error/failed），outcome 记录真实原因
        assert result.status == "timeout"
        assert result.outcome == "runner_exhausted"

        # 2) Idea 终态：可续派，不是 failed
        refreshed = await repos.ideas.get(idea["id"])
        assert refreshed is not None
        assert refreshed["status"] == "exhausted"
        assert refreshed["meta"]["last_outcome"] == "exhausted"
        assert int(refreshed["meta"]["attempt"]) == 1

        # 3) 收尾阶段确实被调用过（run 了两次：主阶段 + 结算）
        assert len(runner.calls) == 2
        assert "收尾阶段" in runner.calls[1]["message"]

        # 4) 下一 tick 必须重派同方向（而不是判图静止）
        policy = Policy(config)
        snapshot = ChallengeSnapshot(
            challenge_id=challenge["id"],
            ideas=[
                IdeaView(
                    id=refreshed["id"],
                    text=refreshed["text"],
                    status=refreshed["status"],
                    asset=refreshed["meta"].get("asset", ""),
                    attempt=int(refreshed["meta"]["attempt"]),
                    max_attempts=0,
                    last_outcome=refreshed["meta"]["last_outcome"],
                    last_outcome_summary=refreshed["meta"].get("last_outcome_summary", ""),
                )
            ],
            running_count=0,
            bootstraps_done=1,
            explores_done=1,
            since_last_spawn_seconds=None,
        )
        action = policy.decide(snapshot)
        assert isinstance(action, SpawnExplore)
        assert action.retry is True
        assert action.idea_id == idea["id"]
    finally:
        await db.close()


async def test_retry_is_bounded_then_failed(tmp_path: Path) -> None:
    """重派预算用完（attempt 达到上限）后不再重派，且不会写 failed（交给人工/下轮策略）。"""
    config, db, repos, challenge, idea = await _setup(tmp_path)
    try:
        await repos.ideas.update_meta(idea["id"], {"attempt": 2, "max_attempts": 2})
        await repos.ideas.update_status(idea["id"], "exhausted", claimed_by="solver_cut1")
        policy = Policy(config)
        snapshot = ChallengeSnapshot(
            challenge_id=challenge["id"],
            ideas=[
                IdeaView(
                    id=idea["id"],
                    text=idea["text"],
                    status="exhausted",
                    attempt=2,
                    max_attempts=2,
                )
            ],
            bootstraps_done=1,
            explores_done=1,
            since_last_spawn_seconds=None,
        )
        action = policy.decide(snapshot)
        assert not isinstance(action, SpawnExplore)
    finally:
        await db.close()
