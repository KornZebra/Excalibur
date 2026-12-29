"""HTTP 交换索引与正文落盘。

能力：
- 全量记录请求/响应头与正文（明文落盘，供事后回查与复现）；
- SQLite 索引支持按 URL、方法、状态码、主机与正文关键字检索；
- 有 FTS5 trigram 时用全文索引，否则自动降级为 SQL LIKE；
- 凭据以 ``cred:<label>`` 引用登记，正文单独 0600 落盘，不混入提示词。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

__all__ = ["TrafficStore", "url_template"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS exchanges (
    id            TEXT PRIMARY KEY,
    ts            REAL NOT NULL,
    method        TEXT NOT NULL,
    url           TEXT NOT NULL,
    url_template  TEXT NOT NULL,
    host          TEXT NOT NULL,
    status        INTEGER NOT NULL DEFAULT 0,
    content_type  TEXT NOT NULL DEFAULT '',
    req_head      TEXT NOT NULL DEFAULT '',
    req_body      BLOB,
    resp_head     TEXT NOT NULL DEFAULT '',
    resp_body     BLOB,
    body_file     TEXT NOT NULL DEFAULT '',
    sha256        TEXT NOT NULL DEFAULT '',
    req_len       INTEGER NOT NULL DEFAULT 0,
    resp_len      INTEGER NOT NULL DEFAULT 0,
    elapsed_ms    INTEGER NOT NULL DEFAULT 0,
    redirects     TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_ex_host ON exchanges(host);
CREATE INDEX IF NOT EXISTS idx_ex_ts ON exchanges(ts);
CREATE INDEX IF NOT EXISTS idx_ex_status ON exchanges(status);
CREATE INDEX IF NOT EXISTS idx_ex_method ON exchanges(method);
CREATE TABLE IF NOT EXISTS credentials (
    id            TEXT PRIMARY KEY,
    label         TEXT NOT NULL,
    source_exchange_id TEXT NOT NULL DEFAULT '',
    endpoint      TEXT NOT NULL DEFAULT '',
    protocol      TEXT NOT NULL DEFAULT '',
    fields        TEXT NOT NULL DEFAULT '[]',
    body_file     TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL
);
"""

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_HEX_RE = re.compile(r"(?<![0-9a-zA-Z])[0-9a-f]{16,}(?![0-9a-zA-Z])", re.I)
_NUM_RE = re.compile(r"(?<=/)\d+(?=/|$)")


def url_template(url: str) -> str:
    """把动态路径段归一化为占位符，便于聚合同类请求。"""
    parsed = urlparse(url or "")
    path = _UUID_RE.sub("{uuid}", parsed.path or "/")
    path = _HEX_RE.sub("{hex}", path)
    path = _NUM_RE.sub("{id}", path)
    return f"{parsed.scheme}://{parsed.netloc}{path}"


class TrafficStore:
    """会话私有 HTTP 交换库。"""

    def __init__(self, root: Path, *, max_body_bytes: int = 2 * 1024 * 1024) -> None:
        self.root = Path(root)
        self.bodies_dir = self.root / "bodies"
        self.credentials_dir = self.root / "credentials"
        self.db_path = self.root / "traffic.db"
        self.max_body_bytes = max_body_bytes
        self.root.mkdir(parents=True, exist_ok=True)
        self.bodies_dir.mkdir(parents=True, exist_ok=True)
        self.credentials_dir.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._fts_available = self._init_fts()
        self._conn.commit()

    def _init_fts(self) -> bool:
        try:
            self._conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS exchanges_fts USING fts5("
                "exchange_id UNINDEXED, url, req_body, resp_body, tokenize='trigram')"
            )
            return True
        except sqlite3.OperationalError:
            return False

    def close(self) -> None:
        self._conn.close()

    @staticmethod
    def _clip(data: bytes | str | None, limit: int) -> bytes:
        if data is None:
            return b""
        raw = data.encode("utf-8", errors="replace") if isinstance(data, str) else data
        return raw[:limit]

    def record(
        self,
        *,
        method: str,
        url: str,
        status: int = 0,
        req_head: str = "",
        req_body: bytes | str | None = None,
        resp_head: str = "",
        resp_body: bytes | str | None = None,
        content_type: str = "",
        elapsed_ms: int = 0,
        redirects: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """记录一次 HTTP 交换，正文落盘并返回索引摘要。"""
        method = (method or "GET").upper()
        req = self._clip(req_body, self.max_body_bytes)
        resp = self._clip(resp_body, self.max_body_bytes)
        digest = hashlib.sha256(resp).hexdigest() if resp else ""
        ex_id = f"ex_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        body_file = ""
        if req or resp:
            rel = f"bodies/{ex_id}.json"
            payload = {
                "request_head": req_head,
                "request_body": req.decode("utf-8", errors="replace"),
                "response_head": resp_head,
                "response_body": resp.decode("utf-8", errors="replace"),
            }
            path = self.root / rel
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            body_file = rel
        host = (urlparse(url).hostname or "").lower()
        row = {
            "id": ex_id,
            "ts": time.time(),
            "method": method,
            "url": url,
            "url_template": url_template(url),
            "host": host,
            "status": int(status or 0),
            "content_type": content_type or "",
            "req_head": req_head[:8000],
            "req_body": req,
            "resp_head": resp_head[:8000],
            "resp_body": resp,
            "body_file": body_file,
            "sha256": digest,
            "req_len": len(req),
            "resp_len": len(resp),
            "elapsed_ms": int(elapsed_ms or 0),
            "redirects": json.dumps(redirects or [], ensure_ascii=False),
        }
        self._conn.execute(
            """INSERT INTO exchanges (
                id, ts, method, url, url_template, host, status, content_type,
                req_head, req_body, resp_head, resp_body, body_file, sha256,
                req_len, resp_len, elapsed_ms, redirects
            ) VALUES (
                :id, :ts, :method, :url, :url_template, :host, :status, :content_type,
                :req_head, :req_body, :resp_head, :resp_body, :body_file, :sha256,
                :req_len, :resp_len, :elapsed_ms, :redirects
            )""",
            row,
        )
        if self._fts_available:
            self._conn.execute(
                "INSERT INTO exchanges_fts (exchange_id, url, req_body, resp_body) VALUES (?, ?, ?, ?)",
                (ex_id, url, req.decode("utf-8", errors="replace"), resp.decode("utf-8", errors="replace")),
            )
        self._conn.commit()
        return self._summary(row)

    @staticmethod
    def _summary(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        get = row.get if isinstance(row, dict) else row.__getitem__
        return {
            "id": get("id"),
            "ts": get("ts"),
            "method": get("method"),
            "url": get("url"),
            "urlTemplate": get("url_template"),
            "host": get("host"),
            "status": get("status"),
            "contentType": get("content_type"),
            "reqLen": get("req_len"),
            "respLen": get("resp_len"),
            "sha256": get("sha256"),
            "bodyFile": get("body_file"),
            "elapsedMs": get("elapsed_ms"),
            "redirects": json.loads(get("redirects") or "[]"),
        }

    def search(
        self,
        *,
        query: str = "",
        method: str = "",
        host: str = "",
        status: int | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """检索交换索引；FTS5 不可用时降级为 LIKE。"""
        limit = max(1, min(100, int(limit or 20)))
        clauses: list[str] = []
        params: list[Any] = []
        if method:
            clauses.append("method = ?")
            params.append(method.upper())
        if host:
            clauses.append("host LIKE ?")
            params.append(f"%{host}%")
        if status is not None:
            clauses.append("status = ?")
            params.append(int(status))
        needle = str(query or "").strip()
        if needle:
            if self._fts_available:
                clauses.append(
                    "id IN (SELECT exchange_id FROM exchanges_fts WHERE exchanges_fts MATCH ?)"
                )
                params.append('"' + needle.replace('"', '""') + '"')
            else:
                clauses.append("(url LIKE ? OR CAST(req_body AS TEXT) LIKE ? OR CAST(resp_body AS TEXT) LIKE ?)")
                params.extend([f"%{needle}%"] * 3)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM exchanges{where} ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        try:
            rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            # trigram 对过短关键字不适用，降级 LIKE
            rows = self._conn.execute(
                "SELECT * FROM exchanges ORDER BY ts DESC LIMIT ?", (limit,)
            ).fetchall()
            rows = [
                r
                for r in rows
                if needle.lower()
                in (str(r["url"]) + str(r["req_body"]) + str(r["resp_body"])).lower()
            ][:limit]
        return [self._summary(r) for r in rows]

    def get(self, exchange_id: str, *, include_body: bool = True) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM exchanges WHERE id = ?", (exchange_id,)).fetchone()
        if row is None:
            return None
        item = self._summary(row)
        if include_body:
            item["requestBody"] = (row["req_body"] or b"").decode("utf-8", errors="replace")[:20000]
            item["responseBody"] = (row["resp_body"] or b"").decode("utf-8", errors="replace")[:20000]
            item["requestHead"] = row["req_head"]
            item["responseHead"] = row["resp_head"]
        return item

    def save_credential(
        self,
        *,
        label: str,
        accounts: list[dict[str, Any]],
        source_exchange_id: str = "",
    ) -> list[str]:
        """保存凭据正文到 0600 文件，返回 ``cred:<label>`` 引用清单。"""
        refs: list[str] = []
        for index, account in enumerate(accounts[:100]):
            clean_label = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(label or "cred"))[:60] or "cred"
            cred_id = f"cred_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
            rel = f"credentials/{cred_id}.json"
            data = {
                "label": clean_label,
                "username": account.get("username") or "",
                "password": account.get("password") or "",
                "token": account.get("token") or "",
                "cookie": account.get("cookie") or "",
                "endpoint": account.get("endpoint") or "",
                "protocol": account.get("protocol") or "",
                "source_exchange_id": source_exchange_id,
            }
            path = self.root / rel
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            self._conn.execute(
                """INSERT INTO credentials
                   (id, label, source_exchange_id, endpoint, protocol, fields, body_file, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cred_id,
                    clean_label,
                    source_exchange_id,
                    data["endpoint"],
                    data["protocol"],
                    json.dumps(sorted(k for k, v in data.items() if v and k not in {"label", "source_exchange_id"})),
                    rel,
                    time.time(),
                ),
            )
            refs.append(f"cred:{clean_label}#{index + 1}")
        if refs:
            self._conn.commit()
        return refs

    def credentials(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, label, source_exchange_id, endpoint, protocol, fields, created_at FROM credentials ORDER BY created_at DESC LIMIT 100"
        ).fetchall()
        return [dict(r) for r in rows]
