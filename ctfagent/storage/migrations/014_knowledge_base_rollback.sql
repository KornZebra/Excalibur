-- 回滚 v14：删除知识库表（正文文件 data/kb/ 不在库内，需手动清理）。
DROP INDEX IF EXISTS idx_kb_source;
DROP INDEX IF EXISTS idx_kb_category;
DROP TABLE IF EXISTS kb_docs;
