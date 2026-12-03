"""P2-12：跨题经验自举（确定性提炼 + 严格匹配注入）。

验收：
1. 提炼：verified 链 → 路径；带 evidence 的 observed fact → 关键结论；failure → 排除清单；
   inferred / 无 evidence 的结论不进经验（不可复现的东西不该变成下一题的先验）；
2. 匹配：只有同 category 且指纹达标才命中，宁可不给也不误导；
3. 渲染：必须带"这不是本题事实"的免责措辞；
4. 落库幂等（同一题重复结束不重复写）；bootstrap 才有注入，explore 不注入。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from ctfagent.config import AppConfig
from ctfagent.orchestrator.dispatcher import Dispatcher
from ctfagent.orchestrator.lessons import (
    LESSON_EXCLUDED,
    LESSON_FACT,
    LESSON_PATH,
    extract_lessons,
    match_lessons,
    render_lessons,
)
from ctfagent.orchestrator.policy import ChallengeSnapshot
from ctfagent.storage import db as db_module
from ctfagent.storage.db import Database
from ctfagent.storage.repos import Repos

pytestmark = pytest.mark.asyncio

CHALLENGE = {
    "id": "chal_a",
    "name": " phar 反序列化上传",
    "category": "web",
    "target": "http://t/upload.php",
    "description": "上传 phar 触发反序列化，读 /flag",
}


def _idea(text: str, status: str, *, at: str, outcome: str = "") -> dict[str, Any]:
    return {
        "id": f"idea_{abs(hash(text)) % 9999}",
        "text": text,
        "status": status,
        "createdAt": at,
        "lastTransitionAt": at,
        "meta": {"last_outcome_summary": outcome} if outcome else {},
    }


class _FakePool:
    def __init__(self) -> None:
        self.specs: list[Any] = []

    def active(self) -> list[Any]:
        return []

    def has_capacity(self) -> bool:
        return True

    def stats(self) -> dict[str, int]:
        return {"active": 0}

    def start(self, spec: Any) -> None:
        self.specs.append(spec)

    def attach_wake(self, event: Any) -> None:
        return None

    def cancel_all(self, reason: str = "") -> None:
        return None

    def results(self) -> list[Any]:
        return []


# ----------------------------------------------------------------------
# 1. 提炼
# ----------------------------------------------------------------------
async def test_extract_path_in_verified_order() -> None:
    ideas = [
        _idea("先扫目录发现 upload.php", "verified", at="2026-01-01T10:00:00"),
        _idea("构造 phar 绕过扩展名校验", "verified", at="2026-01-01T10:20:00"),
        _idea("用 file:// 触发反序列化读 flag", "verified", at="2026-01-01T10:40:00"),
        _idea("试过 SQL 注入", "failed", at="2026-01-01T10:05:00"),
    ]
    lessons = extract_lessons(
        CHALLENGE, ideas=ideas, memories=[], verdict="TERMINATE_SUCCESS", challenge_id="chal_a"
    )
    path = [x for x in lessons if x["kind"] == LESSON_PATH]
    assert len(path) == 1
    assert "扫目录" in path[0]["title"] and "触发反序列化" in path[0]["title"]
    # 顺序必须是"实际走通"的顺序，不是字典序
    assert path[0]["title"].index("扫目录") < path[0]["title"].index("反序列化")


async def test_extract_keeps_only_reproducible_facts() -> None:
    memories = [
        {
            "kind": "fact",
            "summary": "upload.php 只校验扩展名不校验 MIME",
            "confidence": "observed",
            "evidence": "curl -F 'f=@x.phar;type=image/png' → 200 uploaded",
        },
        {"kind": "fact", "summary": "可能存在 SSRF", "confidence": "inferred", "evidence": ""},
        {"kind": "fact", "summary": "没有证据的结论", "confidence": "observed", "evidence": ""},
        {"kind": "failure", "summary": "/admin 需要管理员 token"},
    ]
    lessons = extract_lessons(
        CHALLENGE, ideas=[], memories=memories, verdict="TERMINATE_SUCCESS", challenge_id="chal_a"
    )
    kinds = {x["kind"] for x in lessons}
    assert LESSON_FACT in kinds and LESSON_EXCLUDED in kinds
    fact_body = next(x for x in lessons if x["kind"] == LESSON_FACT)["body"]
    assert "MIME" in fact_body
    assert "SSRF" not in fact_body, "推断不能进经验"
    assert "没有证据" not in fact_body


async def test_extract_only_excluded_for_failure_runs() -> None:
    lessons = extract_lessons(
        CHALLENGE,
        ideas=[],
        memories=[{"kind": "failure", "summary": "/backup 404"}],
        verdict="TERMINATE_EXHAUSTED",
        challenge_id="chal_a",
    )
    assert [x["kind"] for x in lessons] == [LESSON_EXCLUDED]
    assert lessons[0]["verdict"] == "TERMINATE_EXHAUSTED"


# ----------------------------------------------------------------------
# 2. 匹配
# ----------------------------------------------------------------------
def _lesson(kind: str, fingerprint: str, category: str = "web") -> dict[str, Any]:
    return {"id": f"l_{kind}", "kind": kind, "title": "t", "body": "", "category": category,
            "fingerprint": fingerprint}


async def test_match_requires_same_category() -> None:
    from ctfagent.orchestrator.lessons import challenge_fingerprint

    fp = challenge_fingerprint(CHALLENGE)
    lessons = [_lesson(LESSON_PATH, fp, category="pwn")]
    assert match_lessons(lessons, CHALLENGE, threshold=0.3) == []


async def test_match_requires_fingerprint_overlap() -> None:
    lessons = [_lesson(LESSON_PATH, "完全无关的一道 pwn 题：栈溢出 ret2libc")]
    assert match_lessons(lessons, CHALLENGE, threshold=0.3) == []


async def test_match_hits_similar_challenge() -> None:
    lessons = [_lesson(LESSON_PATH, "phar 反序列化上传 http://t/upload.php 读 flag")]
    matched = match_lessons(lessons, CHALLENGE, threshold=0.3, limit=3)
    assert matched and matched[0]["kind"] == LESSON_PATH


# ----------------------------------------------------------------------
# 3. 渲染
# ----------------------------------------------------------------------
async def test_render_carries_disclaimer() -> None:
    block = render_lessons([_lesson(LESSON_PATH, "x")])
    assert "不是本题事实" in block
    assert "重新验证" in block


# ----------------------------------------------------------------------
# 4. 落库与注入
# ----------------------------------------------------------------------
async def _dispatcher(tmp_path: Path):
    config = AppConfig(db_path=str(tmp_path / "lessons.db"))
    database = Database(config.database_path)
    await database.connect()
    repos = Repos(database)
    challenge = await repos.challenges.upsert(dict(CHALLENGE))
    dispatcher = Dispatcher(
        config=config, repos=repos, pool=_FakePool(), interval_seconds=0.05  # type: ignore[arg-type]
    )
    return database, repos, dispatcher, str(challenge["id"])


class _Verdict:
    def __init__(self, value: str) -> None:
        self.value = value


async def test_persist_is_idempotent(tmp_path: Path) -> None:
    database, repos, dispatcher, challenge_id = await _dispatcher(tmp_path)
    try:
        from ctfagent.state.ideas import IdeaService

        idea, _created = await IdeaService(repos).upsert(
            challenge_id, "phar 上传绕过扩展名"
        )

        await IdeaService(repos).transition(
            challenge_id, str(idea["id"]), "testing", actor="system", solver_run_id="s1"
        )
        await IdeaService(repos).transition(
            challenge_id, str(idea["id"]), "verified", evidence_summary="上传成功触发", actor="system",
            solver_run_id="s1",
        )
        await repos.memories.append(
            challenge_id=challenge_id,
            kind="failure",
            summary="/backup 404",
        )

        first = await dispatcher._persist_lessons(challenge_id, _Verdict("TERMINATE_SUCCESS"))
        assert first >= 1
        second = await dispatcher._persist_lessons(challenge_id, _Verdict("TERMINATE_SUCCESS"))
        assert second == 0, "同一题重复结束不应重复写经验"
        assert await repos.lessons.count() == first
    finally:
        await database.close()


async def test_bootstrap_gets_lessons_explore_does_not(tmp_path: Path) -> None:
    database, repos, dispatcher, challenge_id = await _dispatcher(tmp_path)
    try:
        from ctfagent.orchestrator.lessons import challenge_fingerprint

        await repos.lessons.add(
            category="web",
            kind=LESSON_PATH,
            title="解题路径：先扫目录 → phar 上传 → 反序列化读 flag",
            fingerprint=challenge_fingerprint(CHALLENGE),
            source_challenge_id="chal_old",
        )
        dispatcher._worker_setup = lambda challenge: ("prompt", ["read_file"], "worker")  # type: ignore[assignment]
        snapshot = ChallengeSnapshot(challenge_id=challenge_id)

        await dispatcher._spawn(snapshot, task_type="bootstrap", idea=None)
        await dispatcher._spawn(snapshot, task_type="explore", idea={"id": "i1", "text": "t"})

        bootstrap_spec, explore_spec = dispatcher.pool.specs
        assert "同类题经验" in bootstrap_spec.handoff
        assert "不是本题事实" in bootstrap_spec.handoff
        assert "同类题经验" not in explore_spec.handoff, "只有开局需要经验，explore 注入会干扰"
    finally:
        await database.close()


async def test_lesson_switch_off() -> None:
    config = AppConfig()
    off = config.model_copy(
        update={"dispatcher": config.dispatcher.model_copy(update={"lesson_reuse": False})}
    )
    dispatcher = object.__new__(Dispatcher)
    dispatcher.config = off
    dispatcher.repos = None  # type: ignore[assignment]
    assert await dispatcher._lesson_block(CHALLENGE) == ""
    assert await dispatcher._persist_lessons("chal_x", _Verdict("TERMINATE_SUCCESS")) == 0


# ----------------------------------------------------------------------
# 5. 迁移 13
# ----------------------------------------------------------------------
async def test_migration_13_table_and_rollback(tmp_path: Path) -> None:
    database, repos, _dispatcher_obj, _cid = await _dispatcher(tmp_path)
    try:
        await repos.lessons.add(category="web", kind=LESSON_PATH, title="t")
        assert await repos.lessons.count() == 1

        rollback = db_module.load_migration_sql(13, rollback=True)
        for statement in [s.strip() for s in rollback.split(";") if s.strip()]:
            await database.execute(statement)
        with pytest.raises(sqlite3.OperationalError):
            await repos.lessons.count()
    finally:
        await database.close()
