"""v12 Policy 规则（P0-4）：R1c 深度优先 / R1d 同资产限流 / R6a 续派 / R6b 重投 / R7 必产地板。

全部零 LLM、可穷举：每个用例只断言"给定快照 → 给定动作"。
"""

from __future__ import annotations

from pathlib import Path

from ctfagent.config import AppConfig
from ctfagent.orchestrator.policy import (
    ChallengeSnapshot,
    IdeaView,
    Policy,
    SpawnExplore,
    SpawnReason,
    Wait,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _config(*, rules_v2: bool = True, asset_limit: int = 2, floor: int = 2) -> AppConfig:
    config = AppConfig(db_path=":memory:", project_root=REPO_ROOT)
    return config.model_copy(
        update={
            "dispatcher": config.dispatcher.model_copy(
                update={
                    "rules_v2": rules_v2,
                    "asset_parallel_limit": asset_limit,
                    "floor_max_attempts": floor,
                    "stability_window_seconds": 0,
                }
            ),
            "solver": config.solver.model_copy(update={"retry_backoff_seconds": 60}),
        }
    )


def _idea(
    status: str,
    *,
    idea_id: str,
    asset: str = "",
    created_at: str = "2026-01-01T00:00:00+00:00",
    attempt: int = 0,
    max_attempts: int = 2,
    parent_ids: tuple[str, ...] = (),
    age_seconds: float = 0.0,
) -> IdeaView:
    return IdeaView(
        id=idea_id,
        text=f"方向 {idea_id}",
        status=status,
        asset=asset,
        created_at=created_at,
        attempt=attempt,
        max_attempts=max_attempts,
        parent_ids=parent_ids,
        age_seconds=age_seconds,
    )


def _snap(ideas: list[IdeaView], **kw) -> ChallengeSnapshot:
    base = dict(
        challenge_id="ch1",
        ideas=ideas,
        running_count=0,
        bootstraps_done=1,
        explores_done=1,
        since_last_spawn_seconds=None,
    )
    base.update(kw)
    return ChallengeSnapshot(**base)


# ---------------------------------------------------------------------------
# R1c 深度优先
# ---------------------------------------------------------------------------
def test_r1c_prefers_lineage_of_recent_verified() -> None:
    policy = Policy(_config())
    older = _idea("pending", idea_id="idea_old", created_at="2026-01-01T00:00:00+00:00")
    lineage = _idea(
        "pending",
        idea_id="idea_new",
        created_at="2026-01-02T00:00:00+00:00",
        parent_ids=("idea_verified",),
    )
    action = policy.decide(_snap([older, lineage], last_verified_id="idea_verified"))
    assert isinstance(action, SpawnExplore)
    assert action.idea_id == "idea_new"
    assert "R1c" in action.reason


def test_r1c_off_without_anchor() -> None:
    """没有 verified 锚点时退回 FIFO（最老的先派）。"""
    policy = Policy(_config())
    older = _idea("pending", idea_id="idea_old", created_at="2026-01-01T00:00:00+00:00")
    newer = _idea("pending", idea_id="idea_new", created_at="2026-01-02T00:00:00+00:00")
    action = policy.decide(_snap([older, newer]))
    assert isinstance(action, SpawnExplore)
    assert action.idea_id == "idea_old"


# ---------------------------------------------------------------------------
# R1d 同资产限流
# ---------------------------------------------------------------------------
def test_r1d_deprioritises_crowded_asset() -> None:
    policy = Policy(_config(asset_limit=2))
    crowded_a = _idea("pending", idea_id="idea_a", asset="t/login", created_at="2026-01-01T00:00:00+00:00")
    free_b = _idea("pending", idea_id="idea_b", asset="t/upload", created_at="2026-01-02T00:00:00+00:00")
    running = [
        _idea("testing", idea_id="idea_r1", asset="t/login"),
        _idea("testing", idea_id="idea_r2", asset="t/login"),
    ]
    action = policy.decide(_snap([crowded_a, free_b, *running], running_count=2))
    assert isinstance(action, SpawnExplore)
    assert action.idea_id == "idea_b"


def test_r1d_falls_back_when_everything_is_crowded() -> None:
    """所有候选都被限流时宁可撞资产，也不要空转。"""
    policy = Policy(_config(asset_limit=1))
    a = _idea("pending", idea_id="idea_a", asset="t/login", created_at="2026-01-01T00:00:00+00:00")
    running = [_idea("testing", idea_id="idea_r1", asset="t/login")]
    action = policy.decide(_snap([a, *running], running_count=1))
    assert isinstance(action, SpawnExplore)
    assert action.idea_id == "idea_a"


# ---------------------------------------------------------------------------
# R6a 续派（exhausted）
# ---------------------------------------------------------------------------
def test_r6a_retries_exhausted_when_no_pending() -> None:
    policy = Policy(_config())
    idea = _idea("exhausted", idea_id="idea_x", attempt=1, max_attempts=2)
    idea = IdeaView(**{**idea.__dict__, "last_outcome": "exhausted", "last_outcome_summary": "探到 /admin"})
    action = policy.decide(_snap([idea]))
    assert isinstance(action, SpawnExplore)
    assert action.retry is True
    assert action.idea_id == "idea_x"
    assert action.prior_summary == "探到 /admin"
    assert "R6a" in action.reason


def test_r6a_does_not_preempt_ready_pending() -> None:
    """还有没试过的方向时，先把新方向铺开（广度优先于反复续派）。"""
    policy = Policy(_config())
    pending = _idea("pending", idea_id="idea_p", created_at="2026-01-02T00:00:00+00:00")
    exhausted = _idea("exhausted", idea_id="idea_x", attempt=1, max_attempts=2)
    action = policy.decide(_snap([pending, exhausted]))
    assert isinstance(action, SpawnExplore)
    assert action.idea_id == "idea_p"
    assert action.retry is False


def test_r6a_skipped_when_budget_used_up() -> None:
    """attempt 达上限的方向不再续派（否则会无限重跑同一条死路）。"""
    policy = Policy(_config(floor=0))
    idea = _idea("exhausted", idea_id="idea_x", attempt=2, max_attempts=2)
    action = policy.decide(_snap([idea]))
    assert isinstance(action, Wait)


# ---------------------------------------------------------------------------
# R6b 退避重投（blocked）
# ---------------------------------------------------------------------------
def test_r6b_waits_for_backoff() -> None:
    policy = Policy(_config())
    idea = _idea("blocked", idea_id="idea_b", attempt=1, max_attempts=2, age_seconds=10)
    action = policy.decide(_snap([idea]))
    assert isinstance(action, Wait)


def test_r6b_retries_after_backoff() -> None:
    policy = Policy(_config())
    idea = _idea("blocked", idea_id="idea_b", attempt=1, max_attempts=2, age_seconds=120)
    action = policy.decide(_snap([idea]))
    assert isinstance(action, SpawnExplore)
    assert action.retry is True
    assert "R6b" in action.reason


def test_stopped_is_not_auto_retried() -> None:
    """人工停止的方向不自动重派（需要人显式恢复）。"""
    policy = Policy(_config(floor=0))
    idea = _idea("stopped", idea_id="idea_s", attempt=1, max_attempts=2, age_seconds=9999)
    action = policy.decide(_snap([idea]))
    assert isinstance(action, Wait)


# ---------------------------------------------------------------------------
# R7 必产地板
# ---------------------------------------------------------------------------
def test_r7_forces_reason_when_ledger_empty() -> None:
    """图已无方向、连 fact 都没有：不允许静默停摆。"""
    policy = Policy(_config())
    snap = _snap([], facts_count=0, memories_count=0)
    action = policy.decide(snap)
    assert isinstance(action, SpawnReason)
    assert "R7" in action.reason


def test_r7_is_capped() -> None:
    """必产地板按题限次，避免无休止 reason 空转。"""
    policy = Policy(_config(floor=1))
    snap = _snap([], facts_count=0, memories_count=0)
    assert isinstance(policy.decide(snap), SpawnReason)
    assert isinstance(policy.decide(snap), Wait)


def test_r7_does_not_fire_when_facts_exist() -> None:
    """有 fact 的空转交给 R2（带指纹去重），不归 R7。"""
    policy = Policy(_config())
    snap = _snap([], facts_count=3, memories_count=3, reason_fingerprint=(3, 0, False))
    assert isinstance(policy.decide(snap), Wait)


# ---------------------------------------------------------------------------
# 开关回滚
# ---------------------------------------------------------------------------
def test_rules_v2_off_restores_v11_behaviour() -> None:
    """关闭 rules_v2：既不续派 exhausted，也不触发必产地板。"""
    policy = Policy(_config(rules_v2=False))
    exhausted = _idea("exhausted", idea_id="idea_x", attempt=1, max_attempts=2)
    assert isinstance(policy.decide(_snap([exhausted])), Wait)
    empty = _snap([], facts_count=0, memories_count=0)
    assert isinstance(policy.decide(empty), Wait)
