-- 回滚 v11：只删除本迁移新增的表，既有账本数据不受影响。
DROP TABLE IF EXISTS asset_index;
DROP TABLE IF EXISTS solver_traces;
DROP TABLE IF EXISTS challenge_todos;
