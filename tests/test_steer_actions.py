"""P1-7：运行中 steer 纠偏（可执行的方向修正）。

验收（对应方案 §3.5）：
1. 检测结论带 ``action``；开关打开时升级为 system 级「方向修正」，关闭时退回纯提醒；
2. 纠偏有独立配额、同文去重，且**不改 Idea 状态**（方向死没死由模型自己判）；
3. 纠偏只注入一次（消费后清空），不会每轮重复刷屏；
4. D5：别人写入的 failure 与本方向高度相似 → 立即纠偏。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ctfagent.config import AppConfig
from ctfagent.events import EventType
from ctfagent.observer.detector import (
    D1_REPEAT_TOOL,
    D5_IDEA_DISPROVED,
    ObserverDetector,
)
from ctfagent.orchestrator.solver_pool import SolverRun, SolverSpec

pytestmark = pytest.mark.asyncio

IDEA = "在 /api/login 的 user 参数尝试 UNION 注入，读回 users 表里的 flag 字段"


class _Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    async def __call__(self, event_type: str, data: dict) -> None:
        self.events.append((event_type, data))


class _FakeObserver:
    def __init__(self, *, allow: bool = True) -> None:
        self._allow = allow
        self.reminded = 0

    def allow(self, *_args, **_kwargs) -> bool:
        return self._allow

    def mark_reminded(self, *_args, **_kwargs) -> None:
        self.reminded += 1


def _config(*, steer: bool = True, max_steers: int = 3) -> AppConfig:
    base = AppConfig()
    return base.model_copy(
        update={
            "observer": base.observer.model_copy(
                update={"steer_actions": steer, "steer_max_per_solver": max_steers}
            ),
            # 让 _dynamic_context 不触碰 DB：关掉 hint 查询与黑板增量
            "state_v2": base.state_v2.model_copy(update={"enabled": False}),
            "solver": base.solver.model_copy(update={"blackboard_refresh_steps": 0}),
        }
    )


def _bare_run(config: AppConfig, *, emit=None, idea_text: str = IDEA) -> SolverRun:
    run = object.__new__(SolverRun)
    run.config = config
    run.solver_run_id = "solver_x"
    run.run_id = "run_x"
    run.spec = SolverSpec(challenge_id="chal_1", task_type="explore", idea_id="idea_1", idea_text=idea_text)
    run.steers = []
    run._steer_count = 0
    run.reminders = []
    run._seen_hint_ids = set()
    run._bb_steps_since = 0
    run._bb_last_at = 0.0
    run.observer = _FakeObserver()
    run.judge = SimpleNamespace(enabled=False)
    run.repos = None
    run.reminder_hook = None
    run.emit = emit
    return run


# ----------------------------------------------------------------------
# 1. 规则必须给出"可执行动作"，而不只是"哪里不对"
# ----------------------------------------------------------------------
async def test_d1_observation_carries_executable_action() -> None:
    detector = ObserverDetector(AppConfig().observer)
    observation = None
    for _ in range(5):
        observation = detector.note_tool_call(
            "solver_1", "bash", {"command": "curl -s http://t/login?u=admin'"}
        )
        if observation is not None:
            break
    assert observation is not None
    assert observation.rule == D1_REPEAT_TOOL
    assert observation.action
    # 必须给出"换什么"，而不只是"别重复"
    assert "禁止" in observation.action
    for hint in ("编码", "注入点"):
        assert hint in observation.action
    assert observation.to_dict()["action"] == observation.action


# ----------------------------------------------------------------------
# 2. steer()：配额 / 去重 / 不改 Idea 状态
# ----------------------------------------------------------------------
async def test_steer_is_bounded_deduped_and_does_not_touch_idea() -> None:
    recorder = _Recorder()
    run = _bare_run(_config(max_steers=2), emit=recorder)

    assert await run.steer("必须换注入点", rule="D1") is True
    assert await run.steer("必须换注入点", rule="D1") is False  # 同文去重
    assert await run.steer("必须先写账本", rule="D2") is True
    assert await run.steer("第三条", rule="D3") is False  # 配额 2 已满

    assert run.steers == ["必须换注入点", "必须先写账本"]
    steer_events = [d for t, d in recorder.events if t == EventType.EFFICIENCY_REMINDER]
    assert len(steer_events) == 2
    assert all(e.get("kind") == "steer" for e in steer_events)


# ----------------------------------------------------------------------
# 3. 开关：steer 生效时不重复进"可忽略提醒"；关闭时退回旧路径
# ----------------------------------------------------------------------
async def test_remind_upgrades_to_steer_when_enabled() -> None:
    recorder = _Recorder()
    run = _bare_run(_config(), emit=recorder)
    detector = ObserverDetector(AppConfig().observer)
    observation = None
    for _ in range(5):
        observation = detector.note_tool_call("solver_x", "bash", {"command": "nmap -sV 10.0.0.1"})
        if observation is not None:
            break
    assert observation is not None

    await run._observer_remind(observation)
    assert run.steers, "开启 steer_actions 时必须进纠偏队列"
    assert run.reminders == [], "同一条信息不应同时出现在可忽略提醒里"


async def test_remind_falls_back_to_reminder_when_disabled() -> None:
    recorder = _Recorder()
    run = _bare_run(_config(steer=False), emit=recorder)
    detector = ObserverDetector(AppConfig().observer)
    observation = None
    for _ in range(5):
        observation = detector.note_tool_call("solver_x", "bash", {"command": "nmap -sV 10.0.0.1"})
        if observation is not None:
            break
    assert observation is not None

    await run._observer_remind(observation)
    assert run.steers == []
    assert run.reminders, "关闭开关后必须退回 v12 的纯提醒行为"


# ----------------------------------------------------------------------
# 4. 动态上下文：注入一次后清空，措辞必须与"可忽略提醒"区分
# ----------------------------------------------------------------------
async def test_dynamic_context_injects_steer_once() -> None:
    run = _bare_run(_config())
    await run.steer("同一条命令已重复 3 次，本轮禁止再执行等价调用", rule="D1")

    first = await run._dynamic_context()
    assert "方向修正" in first
    assert "禁止" in first
    assert "必须执行" in first
    second = await run._dynamic_context()
    assert "方向修正" not in second, "纠偏不能每轮重复刷屏"
    assert run.steers == []


# ----------------------------------------------------------------------
# 5. D5：别人的 failure 已否定这条路
# ----------------------------------------------------------------------
async def test_d5_triggers_when_new_failure_disproves_idea() -> None:
    run = _bare_run(_config())
    fresh = [
        {
            "kind": "failure",
            "summary": "在 /api/login 的 user 参数尝试 UNION 注入不可行：参数走预编译，无回显也无时间差",
        }
    ]
    await run._check_disproof(fresh)
    assert run.steers, "相似度足够高时必须触发 D5 纠偏"
    assert "先读那条 failure" in run.steers[0]


async def test_d5_ignores_unrelated_failure() -> None:
    run = _bare_run(_config())
    fresh = [{"kind": "failure", "summary": "SSH 弱口令爆破无结果：已换 3 个字典仍 401"}]
    await run._check_disproof(fresh)
    assert run.steers == []


async def test_d5_rule_constant_is_exported() -> None:
    """D5 是新增规则，前端/报表按 rule 分组时需要稳定值。"""
    assert D5_IDEA_DISPROVED == "D5"
