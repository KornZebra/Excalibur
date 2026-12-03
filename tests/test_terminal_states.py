"""v12 终态语义 + 终止门（真值表 + 反例）。

覆盖 P0-1：
1. Idea 状态机真值表（exhausted/blocked/stopped 可重派，failed 为终态）；
2. 结束原因 → 兜底终态的分流映射（预算掐断不得写成 failed）；
3. 终止门：**掐断不得终止**、可重派方向未用完不得终止、连续两次无新认知才 EXHAUSTED；
4. 开关关闭时完全退回 v11 判定。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ctfagent.config import AppConfig
from ctfagent.orchestrator.policy import ChallengeSnapshot, IdeaView, Policy
from ctfagent.orchestrator.termination import TerminationEvaluator, TerminationVerdict
from ctfagent.state.ideas import (
    ALLOWED_TRANSITIONS,
    DEFAULT_MAX_ATTEMPTS,
    RETRYABLE_STATUSES,
    TERMINAL_STATUSES,
    IdeaStatus,
    retry_budget_left,
    status_for_outcome,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _config(*, terminal_v2: bool = True, confirmations: int = 2) -> AppConfig:
    config = AppConfig(db_path=":memory:", project_root=REPO_ROOT)
    return config.model_copy(
        update={
            "solver": config.solver.model_copy(update={"terminal_states_v2": terminal_v2}),
            "termination": config.termination.model_copy(
                update={"settled_confirmations": confirmations}
            ),
        }
    )


def _idea(
    status: str,
    *,
    idea_id: str = "idea_1",
    attempt: int = 1,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    created_at: str = "2026-01-01T00:00:00+00:00",
) -> IdeaView:
    return IdeaView(
        id=idea_id,
        text=f"方向 {idea_id}",
        status=status,
        attempt=attempt,
        max_attempts=max_attempts,
        created_at=created_at,
    )


def _snap(*, ideas: list[IdeaView], **kw) -> ChallengeSnapshot:
    base = dict(
        challenge_id="ch1",
        ideas=ideas,
        running_count=0,
        bootstraps_done=1,
        explores_done=1,
        facts_count=0,
        memories_count=0,
        hints_count=0,
    )
    base.update(kw)
    return ChallengeSnapshot(**base)


# ---------------------------------------------------------------------------
# 1. 状态机真值表
# ---------------------------------------------------------------------------
def test_retryable_statuses_are_not_terminal() -> None:
    assert TERMINAL_STATUSES == {IdeaStatus.VERIFIED, IdeaStatus.FAILED, IdeaStatus.SKIPPED}
    assert RETRYABLE_STATUSES == {
        IdeaStatus.EXHAUSTED,
        IdeaStatus.BLOCKED,
        IdeaStatus.STOPPED,
    }
    assert not (RETRYABLE_STATUSES & TERMINAL_STATUSES)


@pytest.mark.parametrize("status", sorted(RETRYABLE_STATUSES, key=lambda s: s.value))
def test_retryable_can_go_back_to_testing(status: IdeaStatus) -> None:
    assert IdeaStatus.TESTING in ALLOWED_TRANSITIONS[status]


def test_failed_is_terminal_no_retry() -> None:
    """failed 是终态：不允许被重派（否则"已排除"会被反复重跑）。"""
    assert ALLOWED_TRANSITIONS[IdeaStatus.FAILED] == frozenset()


def test_pending_cannot_jump_to_exhausted() -> None:
    """pending 从未被认领，不存在"被掐断"，只能去 testing/skipped。"""
    assert ALLOWED_TRANSITIONS[IdeaStatus.PENDING] == frozenset(
        {IdeaStatus.TESTING, IdeaStatus.SKIPPED}
    )


def test_stopped_cannot_be_marked_failed() -> None:
    """人工停止不是"这条路走不通"，不允许直接判 failed。"""
    assert IdeaStatus.FAILED not in ALLOWED_TRANSITIONS[IdeaStatus.STOPPED]


# ---------------------------------------------------------------------------
# 2. 结束原因 → 兜底终态
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("hard_timeout", IdeaStatus.EXHAUSTED),
        ("soft_timeout_no_progress", IdeaStatus.EXHAUSTED),
        ("runner_max_iterations", IdeaStatus.EXHAUSTED),
        ("max_iterations", IdeaStatus.EXHAUSTED),
        ("error", IdeaStatus.BLOCKED),
        ("runner_error", IdeaStatus.BLOCKED),
        ("cancelled", IdeaStatus.STOPPED),
        ("done", IdeaStatus.EXHAUSTED),
        ("完全没见过的原因", IdeaStatus.EXHAUSTED),
    ],
)
def test_status_for_outcome(outcome: str, expected: IdeaStatus) -> None:
    assert status_for_outcome(outcome) is expected


def test_budget_cut_is_never_failed() -> None:
    """核心约束：预算掐断/超时/正常空转都不得写成 failed。"""
    for outcome in ("hard_timeout", "soft_timeout_no_progress", "runner_max_iterations", "done"):
        assert status_for_outcome(outcome) is not IdeaStatus.FAILED


def test_retry_budget_left() -> None:
    assert retry_budget_left(0, 2) == 2
    assert retry_budget_left(1, 2) == 1
    assert retry_budget_left(2, 2) == 0
    assert retry_budget_left(5, 2) == 0


# ---------------------------------------------------------------------------
# 3. 终止门
# ---------------------------------------------------------------------------
def test_budget_cut_idea_does_not_terminate() -> None:
    """掐断（exhausted，还有重派预算）绝不能被判成"图静止"。"""
    evaluator = TerminationEvaluator(_config())
    snap = _snap(ideas=[_idea("exhausted", attempt=1, max_attempts=2)])
    for _ in range(5):
        assert evaluator.evaluate(snap) is None


def test_blocked_idea_does_not_terminate() -> None:
    evaluator = TerminationEvaluator(_config())
    snap = _snap(ideas=[_idea("blocked", attempt=1, max_attempts=2)])
    assert evaluator.evaluate(snap) is None


def test_exhausted_idea_with_budget_used_up_terminates_after_confirmations() -> None:
    """重派预算用尽（attempt 达到上限）后，才允许判枯竭——且需连续两次无新认知。"""
    evaluator = TerminationEvaluator(_config(confirmations=2))
    snap = _snap(ideas=[_idea("exhausted", attempt=2, max_attempts=2)])
    assert evaluator.evaluate(snap) is None  # 第一次：记录指纹
    assert evaluator.evaluate(snap) is TerminationVerdict.EXHAUSTED


def test_all_failed_terminates_but_not_on_first_tick() -> None:
    evaluator = TerminationEvaluator(_config(confirmations=2))
    snap = _snap(ideas=[_idea("failed"), _idea("failed", idea_id="idea_2")], facts_count=2, memories_count=2)
    assert evaluator.evaluate(snap) is None
    assert evaluator.evaluate(snap) is TerminationVerdict.EXHAUSTED


def test_new_knowledge_resets_settled_streak() -> None:
    """两次判定之间出现新 fact，就不算"枯竭"：新指纹要重新攒够确认次数。"""
    evaluator = TerminationEvaluator(_config(confirmations=2))
    base = _snap(ideas=[_idea("failed")], facts_count=1, memories_count=1)
    assert evaluator.evaluate(base) is None
    grown = _snap(ideas=[_idea("failed")], facts_count=2, memories_count=2)
    assert evaluator.evaluate(grown) is None  # 新认知 → 计数重置为基线
    assert evaluator.evaluate(grown) is TerminationVerdict.EXHAUSTED


def test_reopened_idea_resets_streak() -> None:
    evaluator = TerminationEvaluator(_config(confirmations=2))
    closed = _snap(ideas=[_idea("failed")], facts_count=1, memories_count=1)
    assert evaluator.evaluate(closed) is None
    assert evaluator.evaluate(closed) is TerminationVerdict.EXHAUSTED
    # 又出现一条 pending → 必须重新等两拍
    reopened = _snap(
        ideas=[_idea("failed"), _idea("pending", idea_id="idea_2")],
        facts_count=1,
        memories_count=1,
    )
    assert evaluator.evaluate(reopened) is None


def test_running_solver_prevents_termination() -> None:
    evaluator = TerminationEvaluator(_config())
    snap = _snap(ideas=[_idea("failed")], facts_count=1, memories_count=1, running_count=1)
    assert evaluator.evaluate(snap) is None


def test_switch_off_restores_v11_gate() -> None:
    """关闭 terminal_states_v2：立刻回到"无 open idea 即判静止"的旧行为。"""
    evaluator = TerminationEvaluator(_config(terminal_v2=False))
    snap = _snap(ideas=[_idea("exhausted", attempt=1, max_attempts=2)])
    assert evaluator.evaluate(snap) is TerminationVerdict.EXHAUSTED


# ---------------------------------------------------------------------------
# 4. Policy 侧的派生视图
# ---------------------------------------------------------------------------
def test_snapshot_retryable_ideas_respect_budget() -> None:
    snap = _snap(
        ideas=[
            _idea("exhausted", idea_id="idea_1", attempt=1, max_attempts=2),
            _idea("exhausted", idea_id="idea_2", attempt=2, max_attempts=2),
            _idea("blocked", idea_id="idea_3", attempt=1, max_attempts=2),
            _idea("failed", idea_id="idea_4"),
        ]
    )
    assert {i.id for i in snap.retryable_ideas} == {"idea_1", "idea_3"}
    assert snap.retry_budget_left(snap.ideas[0]) == 1
    assert snap.retry_budget_left(snap.ideas[1]) == 0


def test_retry_max_attempts_falls_back_to_config_side_value() -> None:
    """Idea 未记录 max_attempts（旧数据）时，用快照注入的配置值。"""
    snap = _snap(ideas=[_idea("exhausted", attempt=1, max_attempts=0)], retry_max_attempts=3)
    assert snap.retry_budget_left(snap.ideas[0]) == 2


def test_policy_retries_exhausted_idea() -> None:
    """P0-4 R6a：没有 ready pending 时，必须先续派被掐断的方向。"""
    config = _config()
    policy = Policy(config)
    snap = _snap(ideas=[_idea("exhausted", attempt=1, max_attempts=2)], since_last_spawn_seconds=None)
    action = policy.decide(snap)
    assert type(action).__name__ == "SpawnExplore"
    assert action.retry is True
    assert action.idea_id == "idea_1"
