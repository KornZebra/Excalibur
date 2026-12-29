"""题目级隔离（U18）的回归测试：黑板按 challenge 作用域隔离。

历史问题：``facts`` 以 ``conversation_id`` 为主键 —— 同一题目的多个 Solver 会话各写各的
黑板，控制台看不到彼此的结论；会话升级为题目后，历史事实仍留在会话作用域里「消失」。
若直接按会话读取，又会出现「同项目不同题目互相看到对方结论」的串题风险。

修复：引入统一作用域键 ``scope``（见 :mod:`ctfagent.scope`）：
``challenge:<id>`` 同题共享、跨题隔离；``conversation:<cid>`` 仅属于该会话。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from ctfagent.scope import fact_scope, parse_scope
from ctfagent.storage.db import Database
from ctfagent.storage.repos import Repos


# ---------------------------------------------------------------------------
# 作用域键
# ---------------------------------------------------------------------------
def test_fact_scope_prefers_challenge() -> None:
    assert fact_scope("chal_a", "conv_x") == "challenge:chal_a"
    assert fact_scope(None, "conv_x") == "conversation:conv_x"
    assert fact_scope("  ", "conv_x") == "conversation:conv_x"
    assert fact_scope(None, "") == "conversation:_anon"


def test_parse_scope_roundtrip() -> None:
    assert parse_scope("challenge:chal_a") == ("challenge", "chal_a")
    assert parse_scope("conversation:conv_x") == ("conversation", "conv_x")
    # 兼容裸 conversation_id
    assert parse_scope("conv_legacy") == ("conversation", "conv_legacy")


# ---------------------------------------------------------------------------
# 仓储层隔离
# ---------------------------------------------------------------------------
def _run(tmp_path: Path, body) -> None:
    async def main() -> None:
        db = Database(str(tmp_path / "facts.db"))
        await db.connect()
        try:
            await body(Repos(db), db)
        finally:
            await db.close()

    asyncio.run(main())


def test_challenge_blackboards_are_isolated(tmp_path: Path) -> None:
    async def body(repos: Repos, db: Database) -> None:
        scope_a = fact_scope("chal_a", "conv_1")
        scope_b = fact_scope("chal_b", "conv_2")
        await repos.facts.upsert(scope_a, "web.sqli", summary="A 题注入点")
        await repos.facts.upsert(scope_b, "pwn.heap", summary="B 题堆布局")

        keys_a = [f["key"] for f in await repos.facts.list(scope_a)]
        keys_b = [f["key"] for f in await repos.facts.list(scope_b)]
        assert keys_a == ["web.sqli"]
        assert keys_b == ["pwn.heap"]
        assert await repos.facts.get(scope_a, "pwn.heap") is None
        assert await repos.facts.search(scope_b, "堆") != []
        assert await repos.facts.search(scope_a, "堆") == []

    _run(tmp_path, body)


def test_same_challenge_shares_blackboard_across_conversations(tmp_path: Path) -> None:
    """同一题目的两个会话（控制台 Solver / 升级会话）必须看到同一块黑板。"""

    async def body(repos: Repos, db: Database) -> None:
        solver_a = fact_scope("chal_a", "conv_solver_1")
        solver_b = fact_scope("chal_a", "conv_solver_2")
        assert solver_a == solver_b  # 作用域只看题目
        await repos.facts.upsert(solver_a, "crypto.key", summary="密钥在 0x401210")
        fact = await repos.facts.get(solver_b, "crypto.key")
        assert fact is not None and "0x401210" in fact["summary"]

    _run(tmp_path, body)


def test_conversation_blackboard_isolated_between_conversations(tmp_path: Path) -> None:
    async def body(repos: Repos, db: Database) -> None:
        await repos.facts.upsert(fact_scope(None, "conv_1"), "note.a", summary="会话1")
        await repos.facts.upsert(fact_scope(None, "conv_2"), "note.b", summary="会话2")
        assert [f["key"] for f in await repos.facts.list(fact_scope(None, "conv_1"))] == ["note.a"]
        assert [f["key"] for f in await repos.facts.list(fact_scope(None, "conv_2"))] == ["note.b"]

    _run(tmp_path, body)


def test_rescope_moves_conversation_facts_into_challenge(tmp_path: Path) -> None:
    """会话升级为题目：会话期事实并入题目黑板，原作用域清空。"""

    async def body(repos: Repos, db: Database) -> None:
        conv_scope = fact_scope(None, "conv_1")
        chal_scope = fact_scope("chal_new", "conv_1")
        await repos.facts.upsert(conv_scope, "a.one", summary="来自会话")
        await repos.facts.upsert(conv_scope, "a.two", summary="来自会话 2")
        await repos.facts.upsert(chal_scope, "a.one", summary="题目侧已有更新")  # 较新，应保留

        moved = await repos.facts.rescope(conv_scope, chal_scope)
        assert moved >= 1
        assert await repos.facts.list(conv_scope) == []
        keys = {f["key"]: f["summary"] for f in await repos.facts.list(chal_scope)}
        assert keys["a.two"] == "来自会话 2"
        assert keys["a.one"] == "题目侧已有更新"  # 冲突时较新者胜出

    _run(tmp_path, body)


def test_created_at_is_seconds_not_milliseconds(tmp_path: Path) -> None:
    """回归：旧 upsert 把毫秒时间戳写回秒字段，导致 created_at 放大 1000 倍。"""

    async def body(repos: Repos, db: Database) -> None:
        scope = fact_scope("chal_a", "conv_1")
        first = await repos.facts.upsert(scope, "k", summary="v1")
        created = first["createdAt"]
        second = await repos.facts.upsert(scope, "k", summary="v2")
        assert second["created"] is False
        # createdAt 是毫秒；两次写入后不应出现 1000 倍漂移
        assert abs(second["createdAt"] - created) < 5_000

    _run(tmp_path, body)


def test_schema_has_scope_primary_key(tmp_path: Path) -> None:
    async def body(repos: Repos, db: Database) -> None:
        columns = [r["name"] for r in await db.fetchall("PRAGMA table_info(facts)")]
        assert "scope" in columns and "challenge_id" in columns
        row = await db.fetchone(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='facts'"
        )
        assert "PRIMARY KEY (scope, key)" in (row["sql"] or "")

    _run(tmp_path, body)


# ---------------------------------------------------------------------------
# 工具处理器 → 作用域（集成）
# ---------------------------------------------------------------------------
def test_blackboard_tool_writes_into_conversation_scope(tmp_path: Path) -> None:
    """会话隔离（2026-12-29 修订）：``blackboard_upsert`` 一律写**会话作用域**，
    即使会话绑定了题目——绑定错误（归属推断误绑）不得让会话读到其他题的结论。"""

    async def body(repos: Repos, db: Database) -> None:
        from ctfagent.config import AppConfig
        from ctfagent.tools.builtin.blackboard import blackboard_get, blackboard_upsert
        from ctfagent.tools.context import ToolContext

        config = AppConfig()
        config.project_root = tmp_path
        ctx = ToolContext(
            config=config,
            repos=repos,
            registry=None,  # type: ignore[arg-type]
            execution_service=None,  # type: ignore[arg-type]
            conversation_id="conv_solver",
            challenge_id="chal_a",
        )
        assert ctx.blackboard_scope == "conversation:conv_solver"

        out = await blackboard_upsert({"key": "pwn.heap", "summary": "堆布局确认"}, ctx)
        assert out.is_error is False

        # 会话作用域可见
        assert await repos.facts.get("conversation:conv_solver", "pwn.heap") is not None
        # 题目作用域不可见（绑定不再切换黑板归属）
        assert await repos.facts.get("challenge:chal_a", "pwn.heap") is None
        # 另一个会话不可见（哪怕绑定同一题目）
        assert await repos.facts.list("conversation:conv_other") == []

        other = ToolContext(
            config=config,
            repos=repos,
            registry=None,  # type: ignore[arg-type]
            execution_service=None,  # type: ignore[arg-type]
            conversation_id="conv_other",
            challenge_id="chal_a",
        )
        got = await blackboard_get({"key": "pwn.heap"}, other)
        assert got.is_error is True  # 会话隔离：读不到其他会话的黑板

        # 子代理通过 blackboard_conversation_id 共享父会话黑板
        child = ToolContext(
            config=config,
            repos=repos,
            registry=None,  # type: ignore[arg-type]
            execution_service=None,  # type: ignore[arg-type]
            conversation_id="conv_child",
            blackboard_conversation_id="conv_solver",
            challenge_id="chal_a",
        )
        got2 = await blackboard_get({"key": "pwn.heap"}, child)
        assert got2.is_error is False and "堆布局确认" in got2.content

    _run(tmp_path, body)


# ---------------------------------------------------------------------------
# 绑定动作同步黑板（回归：绑定后黑板「看起来被清空」）
# ---------------------------------------------------------------------------
def test_set_challenge_syncs_conversation_facts_into_challenge(tmp_path: Path) -> None:
    """会话先解题后绑定题目（运行中自动归题 / flag 归题）：
    绑定动作必须把会话作用域的黑板同步进题目作用域，否则前端按题目作用域查询会看到空黑板。"""

    async def body(repos: Repos, db: Database) -> None:
        await repos.conversations.create(conversation_id="conv_run", title="先解题后归题")
        conv_scope = fact_scope(None, "conv_run")
        await repos.facts.upsert(conv_scope, "recon.port", summary="目标 8443 是 HTTPS")
        await repos.facts.upsert(conv_scope, "crypto.hint", summary="RSA 低指数")
        await repos.facts.upsert(fact_scope("chal_b2c", "conv_run"), "recon.port", summary="题目侧已有更新")

        await repos.conversations.set_challenge("conv_run", "chal_b2c")

        chal = fact_scope("chal_b2c", "conv_run")
        keys = {f["key"]: f["summary"] for f in await repos.facts.list(chal)}
        assert keys["crypto.hint"] == "RSA 低指数"       # 会话侧结论已同步
        assert keys["recon.port"] == "题目侧已有更新"     # 冲突时较新者胜出
        # 会话作用域保留（解绑/删题后历史结论仍可回查）
        assert len(await repos.facts.list(conv_scope)) == 2
        # 同步行的 challenge_id 已登记
        row = await db.fetchone(
            "SELECT COUNT(*) AS n FROM facts WHERE scope=? AND challenge_id='chal_b2c'", (chal,)
        )
        assert int(row["n"]) == 2

    _run(tmp_path, body)


def test_set_challenge_sync_is_idempotent(tmp_path: Path) -> None:
    """重复绑定 / 幂等绑定不得产生重复或覆盖较新的题目侧数据。"""

    async def body(repos: Repos, db: Database) -> None:
        await repos.conversations.create(conversation_id="conv_run", title="幂等绑定")
        conv_scope = fact_scope(None, "conv_run")
        await repos.facts.upsert(conv_scope, "web.param", summary="idor 参数 user_id")
        await repos.conversations.set_challenge("conv_run", "chal_x")
        await repos.conversations.set_challenge("conv_run", "chal_x")  # 幂等重复绑定
        # 题目侧随后被 Agent 更新为更值
        chal = fact_scope("chal_x", "conv_run")
        await repos.facts.upsert(chal, "web.param", summary="确认越权读取他人订单")
        # 再次触发同步（换会话角度不必要；直接再同步一次验证较新者胜）
        await repos.conversations.set_challenge("conv_run", "chal_y")
        await repos.conversations.set_challenge("conv_run", "chal_x")
        await repos.conversations.set_challenge("conv_run", "chal_x")

        keys = {f["key"]: f["summary"] for f in await repos.facts.list(chal)}
        assert keys["web.param"] == "确认越权读取他人订单"
        row = await db.fetchone("SELECT COUNT(*) AS n FROM facts WHERE scope=?", (chal,))
        assert int(row["n"]) == 1  # 无重复

    _run(tmp_path, body)
