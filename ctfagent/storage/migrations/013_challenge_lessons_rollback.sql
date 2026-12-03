-- 回滚 v13：删除经验表（本迁移只新增表，既有账本数据不受影响）。
DROP INDEX IF EXISTS idx_lessons_source;
DROP INDEX IF EXISTS idx_lessons_category;
DROP TABLE IF EXISTS challenge_lessons;
