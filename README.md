<div align="center">

<img src="web/logo.png" alt="Excalibur" width="64" height="64" />

# 湖中剑 · Excalibur

**AI 原生 CTF 自主解题智能体平台**

<p>
  <img src="https://img.shields.io/badge/Version-1.4.0-2ea44f?style=for-the-badge" alt="Version" />
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/FastAPI-109989?style=for-the-badge&logo=FASTAPI&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/SQLite-003B57?style=for-the-badge&logo=sqlite&logoColor=white" alt="SQLite" />
  <img src="https://img.shields.io/badge/License-MIT-yellow?style=for-the-badge" alt="License" />
</p>
<p>
  <img src="https://img.shields.io/badge/Kali%20Linux-557C94?style=for-the-badge&logo=kalilinux&logoColor=white" alt="Kali Linux" />
  <img src="https://img.shields.io/badge/Burp%20Suite-FF6633?style=for-the-badge&logo=burpsuite&logoColor=white" alt="Burp Suite" />
  <img src="https://img.shields.io/badge/Wireshark-1679A7?style=for-the-badge&logo=wireshark&logoColor=white" alt="Wireshark" />
  <img src="https://img.shields.io/badge/Metasploit-2596CD?style=for-the-badge&logo=metasploit&logoColor=white" alt="Metasploit" />
  <img src="https://img.shields.io/badge/Nmap-2E5C8A?style=for-the-badge" alt="Nmap" />
  <img src="https://img.shields.io/badge/pwntools-3B4A6B?style=for-the-badge" alt="pwntools" />
</p>
<p>
  <img src="https://img.shields.io/badge/Linux-FCC624?style=for-the-badge&logo=linux&logoColor=black" alt="Linux" />
  <img src="https://img.shields.io/badge/Windows-0078D6?style=for-the-badge&logo=windows&logoColor=white" alt="Windows" />
  <img src="https://img.shields.io/badge/Docker-2CA5E0?style=for-the-badge&logo=docker&logoColor=white" alt="Docker" />
  <img src="https://img.shields.io/badge/Bash-4EAA25?style=for-the-badge&logo=gnubash&logoColor=white" alt="Bash" />
  <img src="https://img.shields.io/badge/LLM-OpenAI%20Compatible-412991?style=for-the-badge&logo=openai&logoColor=white" alt="LLM" />
</p>

理题、侦察、分析、利用、提取、复盘，全流程自动闭环。

*无数长夜之下，骑士挥剑奔赴黎明，自幽沉湖心递来的锋芒，曾许诺予执剑者破晓的权柄。*

</div>

---

## 📖 项目简介

**Excalibur（湖中剑）** 是一个用 Python 构建的 CTF 自主解题智能体平台。输入题目描述与附件，代理会自主完成
**理题 → 侦察 → 分析 → 利用尝试 → Flag 提取 → 解题报告** 的完整闭环。

它不是"给模型套一层工具调用"的壳，而是一套围绕 LLM 搭建的**控制系统**：外置调度回路、状态账本、
渲染式上下文、双阶段收尾、多模式人工审查、全链路事件流——让模型专注做它擅长的事：理解状态、决定下一步。

---

## ✨ 核心特性

| 能力 | 说明 |
|---|---|
| 🧠 **ReAct 自主解题** | 单轮迭代上限可配（默认 500），工具超时、无输出终止、并发上限均可调 |
| 🕸️ **多代理编排** | 单代理 / 多代理（deep）双模式；按 Web、Pwn、Crypto、Reverse、Misc、Recon 方向派发子代理 |
| 📒 **状态账本 + 黑板** | Idea / Memory 双账本沉淀结论，黑板跨会话共享事实与协议接口 |
| 🛡️ **三模式 HITL 审查** | 完全访问 / 白名单 / 逐步确认，命令执行前拦截，超时 fail-closed |
| 🔀 **模型管理** | 多通道增删改、连通性探测、发送键旁随时切换，选择按会话持久化 |
| 🏆 **竞赛模式** | 同时支持 Arena 单题制（current / next / submit）与列表式平台的题目池同步 |
| 📊 **数据看板** | Flag 捕获、工具调用、趋势与分类分布，按项目维度聚合 |
| 🕶️ **极简隐藏模式** | 独立窗口的轻量对话界面，含编解码工具箱伪装面 |
| 🧹 **文本安全** | 孤立代理字符清洗（四道闸门），避免脏文件名导致模型调用崩溃 |
| 📚 **知识库（KB）** | 导入优质 writeup（.md / 会话 WP 一键沉淀），SHA256 去重、技术标签加权检索；Agent 卡点时自动检索同类题参考，命中内容自动脱敏 flag 防泄题 |
| 🩺 **模型健康池** | 多通道限流指数冷却（30s→300s）、按上下文窗口预算筛选与补全钳制、同优先级轮询（可配），`/api/models/health` 实时观测通道状态与用量 |
| 🧩 **可编程自定义工具** | `python / bash / http` 三类 runner，脚本写工作区 `.custom_tools/`，参数经环境变量注入，复用超时 / 审查 / 留痕治理链路 |
| 🗺️ **黑板作用域治理** | 黑板按「题目优先」作用域隔离；会话绑定题目时自动同步会话期结论进题目黑板，跨入口幂等一致 |

---

### 📚 知识库：把解题经验沉淀为可检索资产

知识库是**跨题、跨会话的外源参考库**（与黑板/账本的会话内定位互补）：

- **导入**：知识库页面上传 `.md` writeup（可多选），或把会话 WP 面板的成果一键沉淀；SHA256 去重，重复导入自动跳过
- **打标**：导入时自动解析技术标签（30+ 词典：padding oracle、共模攻击、UAF、SSRF…）、推断题目分类、抽取摘要卡
- **自动检索**：Agent 多轮尝试仍无进展时（研究账本 continuation 提示），自动用 `kb_search` 按分类 / 技术关键词检索同类题参考，`kb_read` 分页阅读；命中思路以 `reference` 类型记入研究账本
- **安全边界**：检索摘要与工具读取一律抹除 flag（保留前缀 `<FLAG-REDACTED>`），防止他题 flag 泄题；完成判定只认工具证据，知识库内容不参与完成门

---

## 📸 界面预览

<img src="docs/screenshots/readme_login.png" alt="登录页" />
<p align="center"><sub><b>登录页</b>：赛博风格粒子场景（群山 → 城市 → EXCALIBUR → 湖中剑），暗色 / 明亮双主题，PBKDF2 管理员鉴权</sub></p>

<table>
  <tr>
    <td width="50%">
      <img src="docs/screenshots/readme_chat.png" alt="对话界面" />
      <br /><sub><b>对话界面（暗色主题）</b>：题目分类快捷入口、项目 / 审查模式 / 模型一键切换，右侧 WP 面板一键导出 Markdown / Word</sub>
    </td>
    <td width="50%">
      <img src="docs/screenshots/readme_model.png" alt="模型选择" />
      <br /><sub><b>模型选择</b>：发送键旁切换通道，选择按会话持久化</sub>
    </td>
  </tr>
</table>

<img src="docs/screenshots/readme_config.png" alt="配置与模型管理" />
<p align="center"><sub><b>配置页</b>：模型卡片化管理（测试 / 编辑 / 设为默认 / 删除），参数分区表单</sub></p>

---

## 🚀 快速开始

### 环境要求

- **Python ≥ 3.11**
- 可选：Docker（容器化部署）、Kali 工具链（nmap / ffuf / gdb / binwalk 等，按需安装，缺失的工具会被自动跳过）

### 1. 获取代码

```bash
git clone https://github.com/KornZebra/Excalibur.git
cd Excalibur
```

### 2. 一键启动（推荐）

```bash
python3 run.py
```

脚本会自动完成：创建 `.venv` → 安装依赖 → 生成 `config.yaml` → 启动 Web 服务。

### 3. 填写模型密钥

编辑 `config.yaml`，填入任意 OpenAI 兼容服务商的密钥：

```yaml
ai:
  default_channel: main
  channels:
    main:
      name: GLM-5.3-flash
      provider: openai_compatible
      base_url: https://api.siliconflow.cn/v1
      api_key: "sk-REPLACE_WITH_YOUR_KEY"   # ← 换成你自己的 Key
      model: zai-org/GLM-5.3-Flash
```

> 也可以启动后进入「配置 → AI 通道」用界面添加 / 编辑模型，无需改文件。

### 4. 访问

浏览器打开 **http://127.0.0.1:8080**，新建会话，粘贴题目描述或拖入附件即可开始。

> **登录鉴权（默认启用）**：首次访问会被重定向到 `/login`，按页面提示**初始化管理员账号**
> （用户名默认 `admin`，密码至少 8 位）。密码只以 PBKDF2 哈希写入 `config.yaml` 的 `auth` 段，
> 之后每次启动用该账号登录；服务重启后内存会话失效，需要重新登录。
> 忘记密码：把 `config.yaml` 里的 `auth.password` 改回 `""` 并重启，再打开 `/login` 重新初始化。
> 不需要登录（仅本机使用）：把 `auth.enabled` 设为 `false` 即可恢复免登录模式。

登录页采用纯暗极简科技风格（视觉参考 `cyber.chainreactors.cn/login`）：左侧为 three.js
28 秒闭环场景，背景与粒子分工明确——**群山与城市是线条绘制的静态铺满背景**（8 层群山等高线、
疏朗建筑线框与 8 座网络基站（仅保留面向镜头的竖边，克制不杂乱），构造时固定顶点、仅整体淡入淡出切换，不做逐帧顶点位移），
纯暗、无泛光与光带；**唯一动态运动的是约 944 颗纯点粒子群**。粒子依次经历：沿铺满的群山
山脊自左向右逐颗蔓延汇聚 → 群山淡出、城市淡入，粒子迁移至各网络基站 → 在建筑群各基站间
蔓延铺开 → 在城市背景下先逐字汇聚成单词 `EXCALIBUR` 并定格 → 再由单词螺旋汇聚并点亮为
`logo.png` 彩色像素轮廓 → 散回群山闭环；
成剑阶段为 3D 浮雕柔光粒子剑：每格双粒子沿 Z 轴挤出正/背两层（剑脊厚、刃部薄），剑体绕
长轴缓慢滚转，脊线亮、刃部暗呈现立体；粒子沿用上一版圆形柔光点样式，颜色取
`login-logo-data.js` 逐像素精确 RGB（`LOGO_RGB_HEX`，472 像素 × 6 hex，与原图 0 偏差），
背面层压暗避免加色过曝；冷白细点 + 单一朱红信标，配 Catmull-Rom 运镜与按键/失败/成功脉冲，
并保留柔和的线条城市背景作衬托。右侧为下划线式原创登录表单（切角剑锋按钮），不展示分幕说明与时间进度。
默认明亮主题，支持明亮 / 暗色两套主题切换、`prefers-reduced-motion` 成剑定帧，以及 WebGL
不可用时的 CSS 静态降级；登录成功时把登录页主题写入 `ctfa.theme`，主控制台沿用同一主题。
移动端采用「上动画舞台 / 下登录表单」分栏，避免像素剑与表单重叠。
登录成功后的主控制台同样接入主题感知动态背景（`js/console-scene.js`）：铺满的线条城市 +
约 300 颗纯点粒子群在各基站间蔓延汇聚、缓慢呼吸循环；两侧可折叠栏、顶栏与主区统一使用
半透明磨砂令牌（`--bg-glass` / `--bg-glass-2` + `backdrop-filter`），使动态背景贯通整个页面，
同时卡片与控件保持足够对比度不影响可读性，配色跟随 light / dark 两套主题自动切换。

### run.py 参数说明

```bash
python3 run.py                          # 默认启动：0.0.0.0:8080
python3 run.py --host 127.0.0.1         # 只监听本机，不暴露到局域网
python3 run.py --port 8081              # 换端口（端口冲突时常用）
python3 run.py --skip-install           # 跳过依赖安装，启动更快
python3 run.py --extras "mcp,vision"    # 额外安装可选依赖组
python3 run.py --cli "题目描述"          # CLI 模式，不起 Web 服务
```

| 参数 | 作用 | 默认值 |
|---|---|---|
| `--host` | 监听地址；`127.0.0.1` 仅本机可访问，`0.0.0.0` 允许局域网访问 | 取 `config.yaml` 的 `server.host` |
| `--port` | 监听端口 | 取 `config.yaml` 的 `server.port`（8080） |
| `--skip-install` | 跳过 `pip install -e .`，适合依赖已就绪的场景 | 关闭（会安装） |
| `--extras` | 可选依赖组，逗号分隔：`mcp`（外部 MCP 工具）、`knowledge`（向量检索）、`vision`（图像输入） | 空 |
| `--cli` | 以命令行模式运行，其后参数原样透传给 CLI | — |

### 手动安装（可选）

```bash
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .                # 可选 extras：.[mcp,knowledge,vision]
cp config.example.yaml config.yaml
python3 -m ctfagent.server --port 8080
```

### Docker 方式（可选）

```bash
docker compose -f docker-compose.dev.yml up -d
```

---

## 📁 目录结构

```
Excalibur/
├── ctfagent/               # 后端核心：Agent 内核、API、存储、工具系统
│   ├── agent/              #   ReAct 循环、调度器、上下文渲染、终止判定、研究账本
│   ├── api/                #   FastAPI 路由（对话 / 配置 / 模型 / 看板 / 知识库）
│   ├── models/             #   模型客户端：弹性重试、通道健康池、token 预算估算
│   ├── kb/                 #   知识库：writeup 解析导入、技术标签抽取、flag 脱敏
│   ├── storage/            #   SQLite 仓储层与迁移（黑板作用域、FTS 检索）
│   ├── tools/              #   工具注册与执行治理（含可编程自定义工具）
│   └── competition/        #   竞赛模式引擎（文档解析、协议适配，API 层）
├── web/                    # 前端（原生 JS，无构建链）
├── agents/                 # 子代理角色定义（web / pwn / crypto / reverse / misc / recon）
├── tools/                  # 工具描述（YAML）
├── skills/                 # 技能包
├── tests/                  # 测试用例（约 380 项）
├── docker/                 # 容器化与练习靶场
├── docs/                   # 文档资源（logo、截图）
├── config.example.yaml     # 配置模板（全字段注释）
└── run.py                  # 一键启动脚本
```

---

## ⚙️ 关键配置

| 配置段 | 作用 | 常用项 |
|---|---|---|
| `server` | 服务监听 | `host` / `port` |
| `auth` | Web 登录鉴权 | `enabled`（默认 `true`）/ `username` / `password`（留空=首次访问 `/login` 初始化）/ `session_ttl_hours` / `max_failed_attempts` / `lockout_minutes` |
| `ai` | 模型通道 | `default_channel` / `channels.*.api_key` / `base_url` / `model` |
| `agent` | 运行上限 | `max_iterations` / `tool_timeout_seconds` / `max_concurrent_tools` |
| `hitl` | 人工审查 | `enabled` / `default_reviewer` / `tool_whitelist` |

完整字段见 [`config.example.yaml`](config.example.yaml)。

---

## ⚖️ 合规声明

- 本项目**仅用于 CTF 竞赛环境、自建靶场（本地 Docker / VM）或获得明确书面授权的目标**。
- 系统提示词内置目标范围校验：未提供合法题目目标时，代理会拒绝行动并要求补充信息。
- 项目不包含、也不应被改造用于：针对真实第三方目标的攻击编排、C2、WebShell 持久化控制等场景。
- 使用本项目即表示你理解并同意：对任何无授权使用承担全部责任。

---

## 🙏 参考与致谢

本项目的部分设计思路与交互形态参考了以下开源项目，在此致谢：

| 项目 | 参考内容 |
|---|---|
| [deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness) | 前端交互：对话轮次导航轨（TurnNavigator）的固定节距梯子与指针命中模型、模型选择器（ModelSelect）的布局与交互 |
| [AIPentest/CyberStrikeAI](https://github.com/AIPentest/CyberStrikeAI) | 前端交互：对话轮次指示条的形态设计 |
| [oritera/Cairn](https://github.com/oritera/Cairn) | 架构设计：以 Fact / Intent / Hint 三原语建模状态空间搜索、Dispatcher 单进程调度与并发限流、上下文外置等思路 |

以上项目的代码版权归各自作者所有，分别遵循 MIT、Apache-2.0、AGPL-3.0 许可证；
本项目仅借鉴其设计思路，并在自身技术栈（Python + 原生 JavaScript）上独立实现。

README 徽章样式参考 [Badges4-README.md-Profile](https://github.com/alexandresanlim/Badges4-README.md-Profile)。

---

## 📄 许可证

本项目基于 [MIT License](LICENSE) 开源。
