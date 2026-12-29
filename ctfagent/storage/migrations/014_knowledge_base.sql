-- v14：知识库（KB）——外源优质 writeup 的全局共享参考库
--
-- 定位：跨题目、跨会话的全局资产（与 Lessons=自产短经验、blackboard=单题过程态区分）。
-- 正文 md 落盘在 data/kb/<id>.md，库内只存元数据与摘要卡；
-- 全文检索用 FTS5（trigram 不可用时由 KbRepo 降级为 LIKE，因此 FTS 表不放迁移里）。
--
-- 纯增表，不修改既有表；旧库升级后该表为空，行为不变。
CREATE TABLE IF NOT EXISTS kb_docs (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT 'misc',
    tags        TEXT NOT NULL DEFAULT '[]',      -- JSON 数组：技术标签（RSA / SQLi / ROP …）
    summary     TEXT NOT NULL DEFAULT '',        -- 解法路线骨架（摘要卡用，已抹除 flag）
    source_type TEXT NOT NULL DEFAULT 'external', -- session_wp（会话 WP 一键导入）| external（手动上传）
    source_ref  TEXT NOT NULL DEFAULT '',        -- 会话 id / 原文件名
    body_path   TEXT NOT NULL DEFAULT '',        -- 正文 md 落盘路径（相对 data/）
    sha256      TEXT NOT NULL DEFAULT '',        -- 内容去重
    chars       INTEGER NOT NULL DEFAULT 0,
    hits        INTEGER NOT NULL DEFAULT 0,      -- 被检索命中次数（贡献率统计用）
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kb_category ON kb_docs(category, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_kb_source ON kb_docs(source_type, source_ref);
