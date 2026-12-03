-- v13：跨题经验自举（P2-12）
--
-- challenge_lessons 存"可复用的一题一课"：
--   * 成功题：verified 的 Idea 链（= 解题路径）+ 关键 observed fact；
--   * 失败/超时题：被排除的路径（= 开局检查清单的负样本）。
--
-- fingerprint 是题目卡归一化文本，配合 category 做**严格匹配**；只有题型相似才注入
-- bootstrap，避免把无关经验当先验（那比没有经验更糟）。
--
-- 纯增表，不修改既有表；旧库升级后该表为空，行为不变。
CREATE TABLE IF NOT EXISTS challenge_lessons (
    id                  TEXT PRIMARY KEY,
    category            TEXT NOT NULL DEFAULT '',
    kind                TEXT NOT NULL DEFAULT 'path',   -- path|excluded|fact
    title               TEXT NOT NULL,
    body                TEXT NOT NULL DEFAULT '',
    fingerprint         TEXT NOT NULL DEFAULT '',
    source_challenge_id TEXT NOT NULL DEFAULT '',
    verdict             TEXT NOT NULL DEFAULT '',
    hits                INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lessons_category ON challenge_lessons(category, created_at);
CREATE INDEX IF NOT EXISTS idx_lessons_source ON challenge_lessons(source_challenge_id);
