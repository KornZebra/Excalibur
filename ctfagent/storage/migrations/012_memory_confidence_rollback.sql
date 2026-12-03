-- 回滚 v12：删除写回纪律的两列（SQLite 3.35+ 支持 DROP COLUMN）。
DROP INDEX IF EXISTS idx_memories_confidence;
ALTER TABLE memories DROP COLUMN confidence;
ALTER TABLE memories DROP COLUMN evidence;
