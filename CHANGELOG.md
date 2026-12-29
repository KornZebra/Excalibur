# 变更日志

本项目遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)。
所有机制类改动均带独立开关，关闭即退回旧行为，升级不需要改配置。

## [1.4.1] - 2026-12-29

### 修复 · thinking 模式多轮调用 400

- GLM/SiliconFlow 等 thinking 端点要求多轮对话时 assistant 历史携带 `reasoning_content`
  字段（错误信息：The reasoning_content in the thinking mode must be passed back to the API），
  此前序列化层从不输出该字段，导致第二轮调用起全部通道 400。
- `ChatMessage.to_openai(echo_reasoning=)` 支持 assistant 消息回传 `reasoning_content`
  （历史缺失时以空串占位）；新增通道配置 `ai.channels.*.echo_reasoning`：
  `None`（默认，自动探测：首次命中该 400 时自动开启并进程内记忆）/ `true` 强制回传 /
  `false` 禁止回传（DeepSeek 官方端点拒绝该字段，保持旧行为）。
- 回归测试 `tests/test_echo_reasoning.py`（7 项）：序列化字段、自动探测翻转、
  显式开/关语义、无关 400 不误翻转。

## [1.4.2] - 2026-12-29

### 修复 · 截断治理与补全预算

- **思考流退化重复止损**：thinking 模型的循环思考会把 max_tokens 静默烧光
  （finish_reason=length 且无 tool_calls），退化重复检测从正文流扩展到思考流
  （同一保守阈值），提前中止省下剩余预算。
- **max_tokens 超限自适应**：端点对补全预算返回 400 时客户端折半并记忆
  （通道级持久，下限 4096），可放心把 `max_completion_tokens` 配到端点未验证的大值。
- **截断错误信息带诊断参数**：错误提示现在包含 finish_reason 与本轮实际生效的
  `max_tokens` 预算（`ModelResponse.raw` 透传）。
- 续跑提示（TRUNCATION_CONTINUE_PROMPT）补充 thinking 模式指引：
  思考内容同样占用生成长度，请压缩思考立即行动。
- 回归测试 `tests/test_max_tokens_cap.py`（3 项）。

### 修复 · 工具清单重复导致的 503（Kimi 网关 11152）

- 注册表是进程级长寿对象：研究工具（research_status/record/recall）每轮运行
  重新注册同名新定义，第二轮起「可见工具 + 新研究工具」拼接使 schemas 数组
  含重复工具名。OpenAI/DeepSeek 容忍重复，Kimi 等严格网关直接拒绝
  （`the tool name is invalid or duplicated`）。
- 修复：组装点统一过 `dedupe_tools_by_name` 闸门（研究工具组装时先剔除
  注册表中的旧定义再追加新定义）；回归测试 `tests/test_tool_dedupe.py`（3 项）。

### 修复 · 会话隔离（黑板/工作区串题）

- 归属推断按首条消息**子串匹配题名**自动绑定会话到题目，曾把 supersql 会话误绑到
  ClearLedger：黑板作用域随之切到 `challenge:clearledger`，WP 混入其他题的
  `rev.vm.*` 条目。
- 修复后**黑板一律会话作用域**（`conversation:<cid>`）：不同会话不管是否绑定题目、
  是否同项目，黑板完全独立；子代理仍通过 `blackboard_conversation_id` 共享父会话。
- **工作区一律会话私有**：绑定题目的会话不再共享 `workspace/challenge/<id>`；
  题目工作区保留供题目导入/升级迁移。
- 运行循环与 flag_submit **不再自动绑定会话到题目**；归属推断仅写
  `flags.challenge_id`（统计维度），不影响黑板与 WP。
- 前端黑板/WP 面板按会话作用域查询（`/api/facts` 只传 conversation_id 时忽略绑定）。
- 存量修复脚本：challenge 作用域中各会话亲写条目回迁会话作用域（较新者胜），
  解绑确认误绑的会话。

### 新增 · WP 重新生成

- `POST /api/conversations/{id}/writeup/regenerate`（`extra_requirements` 可选）：
  单次 LLM 调用基于会话黑板/执行记录/flag/旧 WP 底稿重写 `writeup.md`，不启动任务。
- WP 写作规范：关键步骤每一步要有**详细的分析过程**（假设→依据→操作→观察→结论）；
  文末附**完整可运行的 exp 脚本**（单文件、可直接保存运行）。系统提示词与
  report_generate 工具描述同步加入该规范。
- 前端 WP 栏目新增「重新生成」按钮：弹层可选填额外要求，留空按默认规范。

### 修复 · 任务进度栏切换会话后消失

- 按会话记录最近一次任务进度；切换回运行中的会话时恢复进度栏显示并重连事件流，
  下一个 progress 事件自动刷新为实时内容。
- 进度栏支持点击折叠 / 展开。

## [1.4.0] - 2026-12-29

### 新增 · 知识库（KB）：外源 writeup 沉淀与自动检索

- 存储层新增 `kb_docs` 表（迁移 v14）与 `KbRepo`：FTS5 trigram 全文检索（LIKE 兜底）、
  分类/标签过滤、SHA256 去重、正文落盘 `data/kb/<id>.md`、命中计数。
- 解析导入（`ctfagent/kb/ingest.py`）：30+ 技术标签词典自动打标、分类推断（显式标记 > 标签投票）、
  摘要卡抽取；**检索摘要与工具读取一律抹除 flag**（保留 `<FLAG-REDACTED>` 前缀），防止他题泄题。
- Agent 工具新增 `kb_search` / `kb_read`（分页续读）；研究账本 continuation 提示在多轮无进展时
  引导检索知识库，命中思路以 `reference` 类型记入账本（完成门仍只认工具证据）。
- API：`POST /api/kb/import`、`POST /api/kb/from-session/{id}`（会话 WP 一键沉淀）、
  `GET /api/kb`、`GET /api/kb/search`、`GET /api/kb/{id}/raw`（人工查看不脱敏）、`DELETE /api/kb/{id}`。
- 前端新增顶栏「知识库」视图：文件/粘贴导入、检索（关键词 + 分类过滤）、文档卡（标签/来源/命中）、原文查看、删除二次确认；
  会话 WP 面板一键导入按钮。

### 新增 · 模型健康池与补全预算钳制

- `ctfagent/models/health.py`：通道健康池——限流指数冷却（30s 起步、翻倍、封顶 300s，成功复位）、
  瞬时错误短冷却；请求 token 估算（中文 ≈3 字符/token）→ 冷却让位 → 上下文窗口筛选（预留 2048 补全余量）→
  同优先级 spread 轮询（`ai.spread_channels`，默认关闭保持配置顺序优先级）。
- 补全预算钳制：`max_tokens = min(通道补全上限, 窗口余量)`，防止上下文溢出导致的 API 报错。
- 新增 `GET /api/models/health`：通道快照（冷却状态、窗口占用、累计用量）。

### 新增 · 可编程自定义工具

- `runner: python | bash | http` 三类自定义工具：脚本写入工作区 `.custom_tools/`，
  参数经环境变量 `CTFA_ARG_<NAME>` 注入；http runner 复用 `observe_http` 逐跳留痕与范围校验；
  统一走工具治理链路（超时 / HITL 审查 / 执行记录）。

### 新增 · 旁路提问（/btw）→ 1.4.0 已移除

- 1.3.x 曾提供 `/btw` 旁路快问快答（不进会话历史、不打断主研究）；按用户决策在 1.4.0 移除
  （后端端点与前端入口均已删除）。

### 增强 · 黑板作用域一致性

- 修复「会话绑定题目后黑板看起来被清空」：`set_challenge` 绑定变更时自动把会话作用域黑板
  同步进题目作用域（同 key 较新者胜、会话侧保留），覆盖升级/运行中自动归题/flag 归题等全部绑定入口，
  幂等可重复执行；附带存量数据修复脚本与回归测试。

### 移除 · 竞赛指挥台前端

- 按用户决策移除顶栏「竞赛」模块前端（导航入口、指挥台视图与样式）；竞赛引擎与 API 层保留。

### 测试

- 新增 `test_kb.py`（9 项）、`test_model_health.py`（10 项）、`test_custom_scripts.py`（10 项）、
  黑板绑定同步回归（2 项）等；全量约 380 项通过。

## [1.3.0] - 2026-12-26

### 新增 · 会话 WP 一键导出（Markdown / Word）

- 后端新增 `ctfagent/writeup_export.py`：按与 `report_generate` 落盘一致的规则定位会话 WP
  （绑定题目 → `workspace/challenge/<challenge_id>/writeup.md`；未绑定题目 →
  `workspace/conversations/<conversation_id>/work/writeup.md`；标准文件缺失时回退同目录最新
  `writeup*.md`），并实现纯本地 Markdown → Word(`.docx`) 转换（标题、段落、有序/无序列表、
  表格、代码块、引用、分割线、行内加粗/代码/链接，中文字体与代码字体适配）。
- 后端新增 `ctfagent/api/routes_writeup.py` 并注册到 `app.py`：
  `GET /api/conversations/{id}/writeup` 返回 WP 是否可用、标题、大小、更新时间、预览文本与下载地址；
  `GET /api/conversations/{id}/writeup/download?format=md|docx` 以 `Content-Disposition: attachment`
  下发文件（`md` 为 `text/markdown`，`docx` 为 OOXML），未生成 WP 返回 404，鉴权沿用全局登录闸门。
- 前端右侧栏新增 **WP** 标签（黑板 / Flag / WP）：展示生成状态徽标、WP 标题/大小/更新时间、
  内容预览（Markdown 渲染），以及「下载 Markdown (.md)」「下载 Word (.docx)」按钮；
  未选择会话或未生成 WP 时按钮置灰并给出原因；会话运行中 `report_generate` 完成后自动刷新。
- 依赖新增 `python-docx>=1.1`（`pyproject.toml`）。

### 增强 · Docker 镜像预装 CTF 常用工具链

- `docker/Dockerfile` 在原有侦察工具基础上预装常用 CTF 命令行环境：
  - 流量/取证/隐写：`tshark`、`binwalk`、`foremost`、`steghide`、`libimage-exiftool-perl`、
    `fcrackzip`、`pdfcrack`、`zbar-tools`；
  - 逆向/调试/Pwn：`gdb`、`gdb-multiarch`、`libc6-dbg`、`qemu-user`、`gcc`、
    `pwntools`（含 `checksec`）、`ROPgadget`、`one_gadget`、`zsteg`、`pwndbg`；
  - 密码：`hashcat`、`john`、`z3-solver`、`pycryptodome`；
  - Web/信息收集：`sqlmap`、`ffuf`、`dirb`、`whatweb`、`wafw00f`、`whois`、`dnsrecon`、`ruby`。
- `pwndbg`（GDB 增强）随构建上下文内置源码（`docker/pwndbg.tar.gz`）与 `pt-dump` 依赖
  （`docker/pt-dump.tar.gz`），无需在构建阶段访问 GitHub；通过 `/usr/local/bin/gdb` /
  `gdb-multiarch` 包装脚本设置 `PYTHONHOME=/usr/local` 解决 gdb 内嵌 Python 标准库路径不匹配，
  并设置 `PWNDBG_NO_AUTOUPDATE=1` 关闭联网自更新。
- 构建期 apt / PyPI / RubyGems 源可切换为国内镜像（当前 Dockerfile 使用阿里云镜像）。

### 文档

- README 界面预览截图更新为 v1.3.0 新版前端 UI 暗色主题（新增登录页截图；对话界面含右侧栏 WP 面板，
  另有模型下拉与配置页模型卡片），并在核心特性表补充「WP 一键导出」条目。
- 版本号统一升级：`ctfagent/constants.py` 的 `__version__` 与 `pyproject.toml` 均为 `1.3.0`。

## [1.2.0] - 2026-12-25

### 新增 · 登录鉴权与赛博风格登录页

- 后端登录鉴权：`auth` 配置段（默认启用，`enabled: false` 即恢复免登录）、
  `/api/auth/{status,setup,login,logout,me}` 接口、鉴权中间件（未登录访问页面 302 到
  `/login?next=...`，访问 API 返回 401）、进程内会话 + HttpOnly/SameSite=Lax Cookie、
  PBKDF2 密码哈希（首次初始化管理员时只把哈希写回 `config.yaml` 的 `auth` 段）、
  按「来源地址 + 用户名」计数的登录失败锁定。
- 前端登录页 `web/login.html` + `css/login.css` + `js/login.js` + `js/login-scene.js` +
  `js/login-logo-data.js`：左侧 three.js 28 秒闭环场景（视觉参考
  `cyber.chainreactors.cn/login`），背景与粒子分工明确——**群山与城市为静态线条绘制的铺满
  背景**（8 层群山等高线、疏朗建筑线框与 8 座网络基站，仅保留面向镜头竖边，构造时固定顶点、仅整体淡入淡出），
  纯暗、无泛光与光带；**唯一动态层是约 944 颗纯点粒子群**：沿铺满的群山山脊逐颗蔓延汇聚 →
  自然切换为铺满的城市建筑线框，粒子在建筑群各网络基站间蔓延铺开 →
  在城市背景下先逐字汇聚成单词 `EXCALIBUR`（`login-word-data.js` 5×7 点阵字模）并定格 →
  再由单词螺旋汇聚点亮为 `logo.png` 32×32 彩色像素轮廓 → 散回群山复原；成剑时副粒子淡出避免
  加色过曝糊团，并保留柔和线条城市背景作衬托（建筑错落负基底消除贯通地平线）；冷白细点 +
  单一朱红信标、Catmull-Rom 运镜、按键/失败/成功脉冲；右侧原创下划线登录表单（切角剑锋按钮，
  初始化管理员 / 登录两种模式），不展示分幕说明与时间进度；深/浅主题切换、
  `prefers-reduced-motion` 成剑定帧、WebGL 不可用时的 CSS 降级；three.js r160 本地化到
  `web/vendor/three.module.min.js`（无 CDN 依赖）。
- 主控制台接入：`api.js` 任意请求 401 统一跳转登录页（保留哈希路由为 `next`）；
  顶栏显示当前用户与「退出登录」按钮；新增 `js/console-scene.js` 主题感知动态背景
  （铺满线条城市 + 约 300 纯点粒子蔓延汇聚，透出在主区底色之下，跟随 light/dark
  两套主题自动切换）；两侧可折叠栏、顶栏与主区统一采用半透明磨砂令牌（`--bg-glass` /
  `--bg-glass-2` + `backdrop-filter`），使动态背景贯通整个页面且保持文字可读性）。
- 高还原度成剑与主题联动：`login-logo-data.js` 新增逐像素精确 RGB（`LOGO_RGB_HEX`，472 像素
  与原图 0 偏差）；`login-scene.js` 成剑为 3D 浮雕柔光粒子剑（保留上一版圆形柔光点样式，
  颜色取精确 RGB，正/背两层 Z 厚度 + 剑脊明暗 + 绕长轴缓慢滚转，背面层压暗防过曝）；
  删除复古 `retro` 主题，仅保留明亮 / 暗色两套；登录页默认明亮，登录成功时同步写入
  `ctfa.theme`，主控制台沿用登录时的页面主题；移动端改为「上动画舞台 / 下登录表单」分栏。
- 测试：新增 `tests/test_auth.py`（密码哈希、会话过期、失败锁定、初始化/登录/登出、
  中间件闸门、前端静态接线）；既有业务测试夹具默认关闭鉴权。

## [1.1.0] - 2026-12-03

本版聚焦一件事：**减少"明明还能救却提前判死"的丢题**，其次是单位成本与结论质量。
调度仍是确定性控制面（零 LLM 决策），模型只做 Worker。

### 新增 · 终态语义与预算（控制面）

- Idea 终态扩展：`exhausted`（预算掐断，可续派）/ `blocked`（外部故障，可重投）/
  `stopped`（人工停止），与 `failed`（真终态）严格区分；`attempt` 自动累加。
- 终止门修正：判 `EXHAUSTED` 现在要求「无方向」**且**「无可重派方向」**且**
  「认知指纹连续 N 次不变」，不再"图一空就结束"。
- 预算对象 `AgentBudget`：`min(步数, 软墙钟, 任务剩余)` 统一成纯函数；命中后进入**结算阶段**
  （工具收缩为账本 + 只读），撞限状态为 `exhausted` 而非失败。
- Policy 新规则：R1c 深度优先 / R1d 同资产限流 / R6a 续派 / R6b 退避重投 / R7 必产地板。

### 新增 · 意图契约与调度时效

- `idea_upsert` 契约 v2：强制 `hypothesis` / `verify_method` / `expected_evidence`，
  并用相似度做**确定性去重**（≥0.85 同资产直接拒绝新建）。
- 触发式调度：Solver 结束即唤醒控制回路（原先平均空转 5s），`debounce` 合并突发；
  账本写出新结论（fact / verified）也会触发一轮决策。
- 运行中 steer 纠偏：把"提醒"升级为**可执行的方向修正**（system 级、独立配额、不改 Idea 状态），
  新增 D5 规则识别"该方向已被别人的失败结论否定"。

### 新增 · 结论质量

- 写回纪律：`memories` 增加 `confidence`(observed/inferred) 与 `evidence`；
  **只有 inferred 支撑的方向不能判 verified**（工具层硬校验）。
- 压缩 pin：上下文压缩时按原文保留已确认事实、已排除路径与未完成方向契约，
  避免摘要把"参数走预编译、无回显"压成"疑似不可用"。
- 目标量化验收：题目要求多个 flag 时，拿够目标数才判成功（单 flag 题行为不变）。

### 新增 · 知识来源与可测性

- 本地知识库默认启用（BM25，语料 `skills/**.md`，零外部依赖）；
  新增 **bootstrap 预注入**：开局即把最相关的方法论片段写进交接包。
- 新增四份方法论语料：Web / 二进制 / 密码 / 取证分诊顺序。
- 跨题经验自举：结束时确定性提炼「解题路径 / 可复现结论 / 已排除路径」，
  开局按题型**严格匹配**后注入（带"不是本题事实"的免责措辞）。
- 新增离线评估工具：`python -m ctfagent.evaluation --db <path>`
  输出成功率、方向成功率、提前终止嫌疑、掐断回收率、单位题成本。

### 变更

- 单条工具结果上限 12KB → **30KB**（减少"截断→重跑一遍命令"）。
- 同一轮连续**只读**工具并发执行（写账本类、子进程类、需人工审批的仍串行）。
- 上下文里的 Memory 按"来源方向"轮转取样，避免同一方向的琐碎结论挤掉其他方向。
- 交接包预算 900 → 2400 字符（容纳契约、经验与方法论注入）。

### 修复

- 强停会话会卡住：模型调用与人工审批都不响应取消信号，前端也不复位运行状态。
- 用户消息显示在对话底部（需切换会话才恢复）：渲染顺序与助手卡复用问题。
- 收尾忘记 `idea_transition` 时 Idea 永远停在 `testing`，导致挑战只能等超时。
- 租约续期绕过状态机，会把未认领 Idea 偷改成 `testing` 且漏计 `attempt`。
- 并发已满时先认领后派发，Idea 卡在 `testing` 无人执行。
- 知识库索引标题取文件名，`<skill>/SKILL.md` 全部显示为 `SKILL`，注入后无法区分。

### 迁移

- 数据库 schema `11 → 13`（v11 持久 todo/痕迹/资产索引，v12 写回纪律，v13 跨题经验），
  全部为**增量**表或列，旧库升级后行为不变。

## [1.0.2] - 2026-10-23

- 初始公开版本：v2 黑板模式、Idea/Memory 账本、外置 Dispatcher、HITL 审查、
  作战图与竞赛模式。
