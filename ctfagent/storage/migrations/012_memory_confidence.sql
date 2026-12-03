-- v12：写回纪律（对齐 ARTEX 的 finding 质量约束）
--
-- confidence：这条结论是**实际观测**到的（observed），还是**推断**出来的（inferred）。
--   长 run 后段模型会忘掉"哪条是看到的、哪条是猜的"，于是基于猜测继续利用，
--   最终产出一个漂亮的假结论。把置信度写进账本，渲染时带前缀，模型自己就能区分。
-- evidence：一行证据（命令 + 最关键的一两行输出），压缩时 pin 住不丢。
--
-- 纯增量列，旧库升级后既有记录 confidence='observed'、evidence=''（与旧行为一致）。
ALTER TABLE memories ADD COLUMN confidence TEXT NOT NULL DEFAULT 'observed';
ALTER TABLE memories ADD COLUMN evidence TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_memories_confidence ON memories(challenge_id, confidence);
