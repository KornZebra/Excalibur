-- v11：吸收 ARTEX 的三个机制（保留 Excalibur 的确定性控制面）
--
-- 1) challenge_todos：按题**持久**的 todo 链（会话级 write_todos 不落库、跨 Solver 不可见）。
--    depends_on 为 JSON 数组，元素支持 idea:<id> / todo:<id> / fact:<关键词>。
-- 2) solver_traces：Solver 过程痕迹（尚未升级为 fact 的观察），让其他 Solver 可复用。
-- 3) asset_index：Idea / Memory / Trace 锚定的目标资产（端点/主机/文件等）索引，
--    用于覆盖度视图与重复侦察抑制。
--
-- 全部为新增表，不修改任何既有表；旧库升级后行为不变（新表为空）。
CREATE TABLE IF NOT EXISTS challenge_todos (
    id           TEXT PRIMARY KEY,
    challenge_id TEXT NOT NULL,
    content      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending',
    depends_on   TEXT NOT NULL DEFAULT '[]',
    asset        TEXT NOT NULL DEFAULT '',
    idea_id      TEXT NOT NULL DEFAULT '',
    position     INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_todos_challenge ON challenge_todos(challenge_id, position);
CREATE INDEX IF NOT EXISTS idx_todos_idea ON challenge_todos(idea_id);

CREATE TABLE IF NOT EXISTS solver_traces (
    id            TEXT PRIMARY KEY,
    challenge_id  TEXT NOT NULL,
    solver_run_id TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'observation',
    summary       TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '',
    asset         TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_traces_challenge ON solver_traces(challenge_id, created_at);
CREATE INDEX IF NOT EXISTS idx_traces_run ON solver_traces(solver_run_id);

CREATE TABLE IF NOT EXISTS asset_index (
    id           TEXT PRIMARY KEY,
    challenge_id TEXT NOT NULL,
    asset        TEXT NOT NULL,
    ref_type     TEXT NOT NULL,
    ref_id       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE (challenge_id, asset, ref_type, ref_id)
);
CREATE INDEX IF NOT EXISTS idx_asset_challenge ON asset_index(challenge_id, asset);
