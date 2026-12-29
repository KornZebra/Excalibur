"""HTTP 观测、流量检索与凭据整理工具（P0-2）。

与纯命令行 ``curl`` 的差异：每次请求都留下结构化交换记录（请求/响应头、正文、
重定向链、SHA256、落盘路径），并可被 ``traffic_search`` 全文回查；
凭据只以 ``cred:<label>`` 引用回到模型上下文，明文保存在 0600 文件。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

import httpx

from ..models.types import ToolOutcome
from ..orchestrator.termination import check_target_scope
from ..tools.context import ToolContext
from ..tools.guard import soft_failure
from ..tools.registry import ToolDefinition
from .store import TrafficStore

__all__ = ["build_webtraffic_tools", "extract_credentials", "observe_http", "traffic_store"]

_MAX_REDIRECTS = 8
_MAX_BODY_CHARS = 20_000
_CREDENTIAL_RE = re.compile(
    r"(?i)\b(username|user|login|password|passwd|pwd|token|api[_-]?key|secret|cookie|authorization)\b"
    r"\s*[:=]\s*[\"']?([^\s\"',;}\]]{3,200})"
)


def traffic_store(ctx: ToolContext) -> TrafficStore:
    """按会话工作区惰性获取流量库（并发运行共享同一工作区索引）。"""
    store = ctx.service("traffic")
    if isinstance(store, TrafficStore):
        return store
    store = TrafficStore(ctx.resolved_workspace() / ".traffic")
    ctx.services["traffic"] = store
    return store


def _summary_text(text: str, limit: int = 1200) -> str:
    flat = " ".join(text.split())
    return flat[:limit] + ("…[截断]" if len(flat) > limit else "")


def observe_http(
    store: TrafficStore,
    *,
    url: str,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: str = "",
    follow_redirects: bool = True,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """执行一次 HTTP 请求并逐跳留痕，返回可回查的观测摘要。"""
    method = (method or "GET").upper()
    timeout = max(1.0, min(120.0, float(timeout or 15.0)))
    current_url = str(url or "").strip()
    if not current_url.startswith(("http://", "https://")):
        raise ValueError("url 必须以 http:// 或 https:// 开头")
    hops: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    started = time.monotonic()
    with httpx.Client(follow_redirects=False, timeout=timeout, verify=False) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            req = client.build_request(method, current_url, headers=headers or {}, content=body.encode("utf-8") if body else None)
            resp = client.send(req)
            req_head = "\n".join(f"{k}: {v}" for k, v in req.headers.items())
            resp_head = "\n".join(f"{k}: {v}" for k, v in resp.headers.items())
            record = store.record(
                method=method,
                url=str(req.url),
                status=resp.status_code,
                req_head=req_head,
                req_body=body,
                resp_head=resp_head,
                resp_body=resp.content,
                content_type=resp.headers.get("content-type", ""),
                elapsed_ms=int((time.monotonic() - started) * 1000),
                redirects=hops,
            )
            records.append(record)
            location = resp.headers.get("location")
            if follow_redirects and resp.is_redirect and location:
                hops.append({"from": str(req.url), "to": str(req.url.join(location)), "status": resp.status_code})
                current_url = str(req.url.join(location))
                continue
            break
    last = records[-1]
    last_resp = store.get(last["id"], include_body=True) or {}
    resp_text = str(last_resp.get("responseBody") or "")
    return {
        "exchangeId": last["id"],
        "originalUrl": url,
        "finalUrl": last["url"],
        "status": last["status"],
        "contentType": last["contentType"],
        "redirects": hops,
        "elapsedMs": last["elapsedMs"],
        "bodyBytes": last["respLen"],
        "bodySha256": last["sha256"],
        "bodyFile": last["bodyFile"],
        "bodyPreview": _summary_text(resp_text, 1200),
        "recordedHops": len(records),
    }


def extract_credentials(text: str, *, label: str = "cred", source_exchange_id: str = "") -> list[dict[str, Any]]:
    """从原文确定性提取凭据（不猜测、不生成、不验证），按账号分组。"""
    accounts: list[dict[str, Any]] = []
    current: dict[str, Any] = {"label": label, "endpoint": "", "protocol": ""}
    for match in _CREDENTIAL_RE.finditer(text or ""):
        key = match.group(1).lower()
        value = match.group(2).strip()
        if key in {"username", "user", "login"}:
            if any(current.get(k) for k in ("username", "password", "token", "cookie")):
                accounts.append(current)
                current = {"label": label, "endpoint": "", "protocol": ""}
            current["username"] = value
        elif key in {"password", "passwd", "pwd"}:
            current["password"] = value
        elif key in {"token", "api_key", "api-key", "authorization"}:
            current["token"] = value
        elif key in {"cookie", "secret"}:
            current["cookie"] = value
        if len(accounts) >= 100:
            break
    if any(current.get(k) for k in ("username", "password", "token", "cookie")):
        accounts.append(current)
    return accounts


def _str(desc: str, **extra: Any) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "string", "description": desc}
    node.update(extra)
    return node


def build_webtraffic_tools() -> list[ToolDefinition]:
    """构造 Web 流量观测四工具。handler 从 ``ctx`` 取当前会话的存储，避免并发串台。"""

    async def _observe(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
        url = str(args.get("url") or "").strip()
        challenge = (
            await ctx.repos.challenges.get(ctx.challenge_id) if ctx.challenge_id else None
        )
        scope = check_target_scope({"target": url, "meta": (challenge or {}).get("meta") or {}})
        if not scope.allowed:
            return ToolOutcome.error(soft_failure(f"目标超出授权范围：{scope.reason}", tool="http_observe"))
        try:
            result = observe_http(
                traffic_store(ctx),
                url=url,
                method=str(args.get("method") or "GET"),
                headers=args.get("headers") or {},
                body=str(args.get("body") or ""),
                follow_redirects=bool(args.get("follow_redirects", True)),
                timeout=float(args.get("timeout") or 15.0),
            )
        except Exception as exc:  # noqa: BLE001 - HTTP 错误软失败，不中断研究
            return ToolOutcome.error(
                soft_failure(f"http_observe 请求失败：{type(exc).__name__}: {exc}", tool="http_observe")
            )
        return ToolOutcome.ok(json.dumps(result, ensure_ascii=False))

    async def _search(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
        rows = traffic_store(ctx).search(
            query=str(args.get("query") or ""),
            method=str(args.get("method") or ""),
            host=str(args.get("host") or ""),
            status=args.get("status"),
            limit=int(args.get("limit") or 20),
        )
        return ToolOutcome.ok(json.dumps(rows, ensure_ascii=False))

    async def _get(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
        item = traffic_store(ctx).get(str(args.get("exchange_id") or ""), include_body=True)
        if item is None:
            return ToolOutcome.error("[traffic_get] 未找到该交换记录")
        return ToolOutcome.ok(json.dumps(item, ensure_ascii=False))

    async def _creds(args: dict[str, Any], ctx: ToolContext) -> ToolOutcome:
        text = str(args.get("text") or "")
        exchange_id = str(args.get("exchange_id") or "")
        if not text and exchange_id:
            item = traffic_store(ctx).get(exchange_id, include_body=True)
            if item is None:
                return ToolOutcome.error("[credential_extract] 未找到该交换记录")
            text = "\n".join(
                str(item.get(k) or "") for k in ("requestHead", "responseHead", "requestBody", "responseBody")
            )
        accounts = extract_credentials(text, label=str(args.get("label") or "cred"))
        if not accounts:
            return ToolOutcome.ok("未发现可确定性提取的凭据（本工具不猜测或生成凭据）")
        refs = traffic_store(ctx).save_credential(
            label=str(args.get("label") or "cred"),
            accounts=accounts,
            source_exchange_id=exchange_id,
        )
        return ToolOutcome.ok(json.dumps({"refs": refs, "count": len(refs)}, ensure_ascii=False))

    return [
        ToolDefinition(
            name="http_observe",
            description=(
                "发起 HTTP 请求并逐跳留痕：记录状态码、重定向链、请求/响应头、正文与 SHA256，"
                "返回 exchange_id 供 traffic_get / traffic_search / credential_extract 回查。"
                "仅用于授权范围内的 CTF 靶场与本地服务。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": _str("目标 URL（http/https）"),
                    "method": _str("HTTP 方法", enum=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]),
                    "headers": {"type": "object", "additionalProperties": _str("请求头值")},
                    "body": _str("请求体文本"),
                    "follow_redirects": {"type": "boolean", "description": "是否跟随重定向（默认 true）"},
                    "timeout": {"type": "number", "description": "单请求超时秒数（默认 15）"},
                },
                "required": ["url"],
            },
            handler=_observe,
            source="builtin",
            category="webtraffic",
            always_expose=True,
        ),
        ToolDefinition(
            name="traffic_search",
            description="全文检索本会话已记录的 HTTP 交换（URL / 方法 / 状态码 / 主机 / 正文关键字）。",
            parameters={
                "type": "object",
                "properties": {
                    "query": _str("关键字（URL、请求或响应正文）"),
                    "method": _str("HTTP 方法过滤"),
                    "host": _str("主机名过滤"),
                    "status": {"type": "integer", "description": "状态码过滤"},
                    "limit": {"type": "integer", "description": "返回条数（1-100）"},
                },
            },
            handler=_search,
            source="builtin",
            category="webtraffic",
            always_expose=True,
        ),
        ToolDefinition(
            name="traffic_get",
            description="按 exchange_id 读取某次 HTTP 交换的完整请求/响应头与正文。",
            parameters={
                "type": "object",
                "properties": {"exchange_id": _str("traffic_search 返回的交换 ID")},
                "required": ["exchange_id"],
            },
            handler=_get,
            source="builtin",
            category="webtraffic",
            always_expose=True,
        ),
        ToolDefinition(
            name="credential_extract",
            description=(
                "从给定文本或指定 HTTP 交换中确定性提取账号/密码/Token/Cookie，"
                "明文单独 0600 落盘，仅返回 cred:<标签> 引用；不猜测、不生成、不验证登录态。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "text": _str("原始文本（与 exchange_id 二选一）"),
                    "exchange_id": _str("已记录的 HTTP 交换 ID"),
                    "label": _str("凭据用途标签"),
                },
            },
            handler=_creds,
            source="builtin",
            category="webtraffic",
            always_expose=True,
        ),
    ]
