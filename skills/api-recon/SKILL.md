---
name: api-recon
description: Web/API 题的确定性侦察脚本：从 JS/HTML 提取路由、静态资源与硬编码线索，避免无界盲扫。
---

# API 侦察可执行技能

适用：Web 题拿到前端源码、JS 包、HTML 或 `http_observe` 落盘正文后，需要快速建立「入口地图」。

## 工具链

| 脚本 | 用途 | 用法 |
|---|---|---|
| `scripts/extract_routes.py` | 从 JS/HTML 提取 API 路径、HTTP 方法与参数名 | `python3 skills/api-recon/scripts/extract_routes.py <目录或文件>` |
| `scripts/harvest_static.py` | 收集静态资源引用、隐藏路径与可能的凭据/调试开关 | `python3 skills/api-recon/scripts/harvest_static.py <目录或文件>` |

## 判据

1. 先跑 `extract_routes.py`，把输出中的高价值端点（`/api/*`、`admin`、`debug`、`export`、`upload`）写入黑板；
2. 用 `http_observe` 逐个验证，流量自动落盘；用 `traffic_search` 回查历史响应，避免重复请求；
3. 发现凭据线索时用 `credential_extract` 登记为 `cred:<label>` 引用，不要把明文写回提示词；
4. 提取结果是**候选入口**，不是漏洞结论；每个端点仍需最小可复现验证。
