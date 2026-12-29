"""P0-2：Web 流量留痕、HTTP 观测、凭据整理与可执行侦察技能测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from ctfagent.webtraffic.observation import extract_credentials, observe_http
from ctfagent.webtraffic.store import TrafficStore, url_template

REPO_ROOT = Path(__file__).resolve().parents[1]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/final")
            self.end_headers()
            return
        body = b"<html><script>fetch('/api/v1/items/42')</script>SECRET_MARKER</html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        _ = self.rfile.read(length)
        body = b'{"username":"admin","password":"s3cr3t"}'
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:  # noqa: ANN002
        return


@pytest.fixture
def local_server():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_url_template_normalizes_dynamic_segments() -> None:
    assert "{id}" in url_template("http://127.0.0.1:8080/api/items/42/detail")
    assert "{uuid}" in url_template("https://ctf.local/api/550e8400-e29b-41d4-a716-446655440000")


def test_store_record_search_get_and_fts(tmp_path) -> None:
    store = TrafficStore(tmp_path / ".traffic")
    try:
        rec = store.record(
            method="GET",
            url="http://127.0.0.1:8080/api/v1/items/7",
            status=200,
            resp_body=b"SECRET_MARKER payload",
            content_type="text/plain",
        )
        assert rec["urlTemplate"].endswith("/api/v1/items/{id}")
        assert len(store.search(query="SECRET_MARKER")) >= 1
        assert len(store.search(method="POST")) == 0
        assert len(store.search(status=200, host="127.0.0.1")) == 1
        full = store.get(rec["id"], include_body=True)
        assert full is not None and "SECRET_MARKER" in full["responseBody"]
        assert (tmp_path / ".traffic" / rec["bodyFile"]).is_file()
    finally:
        store.close()


def test_credential_storage_isolated_from_db(tmp_path) -> None:
    store = TrafficStore(tmp_path / ".traffic")
    try:
        accounts = extract_credentials("username=admin password=s3cr3t token=abc123456")
        assert len(accounts) == 1
        assert accounts[0]["username"] == "admin"
        refs = store.save_credential(label="ctf_login", accounts=accounts)
        assert refs == ["cred:ctf_login#1"]
        row = store.credentials()[0]
        assert row["label"] == "ctf_login"
        cred_file = store._conn.execute("SELECT body_file FROM credentials").fetchone()[0]
        path = tmp_path / ".traffic" / cred_file
        assert json.loads(path.read_text(encoding="utf-8"))["password"] == "s3cr3t"
        assert "s3cr3t" not in (tmp_path / ".traffic" / "traffic.db").read_bytes().decode("latin-1")
        if os.name == "posix":
            assert (path.stat().st_mode & 0o777) == 0o600
    finally:
        store.close()


def test_observe_http_records_redirects_and_body(local_server) -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        st = TrafficStore(Path(d) / ".traffic")
        try:
            result = observe_http(st, url=local_server + "/redirect", follow_redirects=True)
            assert result["status"] == 200
            assert result["finalUrl"].endswith("/final")
            assert len(result["redirects"]) == 1
            assert result["recordedHops"] == 2
            assert result["bodySha256"]
            assert "SECRET_MARKER" in result["bodyPreview"]
            assert len(st.search(query="SECRET_MARKER")) >= 1
            post = observe_http(
                st,
                url=local_server + "/login",
                method="POST",
                body="username=admin&password=s3cr3t",
            )
            assert post["status"] == 201
            refs = st.save_credential(
                label="login", accounts=extract_credentials("username=admin password=s3cr3t"),
                source_exchange_id=post["exchangeId"],
            )
            assert refs == ["cred:login#1"]
        finally:
            st.close()


def test_api_recon_scripts_are_executable(tmp_path) -> None:
    sample = tmp_path / "app.js"
    sample.write_text(
        'fetch("/api/v1/items/42", { method: "POST", body: { username: "u", password: "p" } });'
        ' const asset = "/static/main.bak";',
        encoding="utf-8",
    )
    scripts = REPO_ROOT / "skills" / "api-recon" / "scripts"
    routes = json.loads(
        subprocess.check_output([sys.executable, str(scripts / "extract_routes.py"), str(sample)], text=True)
    )
    assert routes["count"] >= 1
    assert routes["routes"][0]["route"] == "/api/v1/items/42"
    assert "POST" in routes["routes"][0]["methods"]
    static = json.loads(
        subprocess.check_output([sys.executable, str(scripts / "harvest_static.py"), str(sample)], text=True)
    )
    assert "/static/main.bak" in static["assets"] or any("main.bak" in a for a in static["assets"])


async def test_http_observe_tool_registered_and_scope_guarded(tmp_path) -> None:
    from ctfagent.tools.context import ToolContext

    from .conftest import FakeModel, build_runtime

    runtime = await build_runtime(tmp_path, FakeModel())
    try:
        from ctfagent.tools.builtin import register_builtins
        from ctfagent.tools.registry import ToolRegistry

        registry = ToolRegistry(expose_all=True)
        register_builtins(registry, runtime.config)
        expected = {"http_observe", "traffic_search", "traffic_get", "credential_extract"}
        assert expected <= {t.name for t in registry.all()}
        tool = registry.get("http_observe")
        assert tool is not None and tool.handler is not None
        ctx = ToolContext(
            config=runtime.config,
            repos=runtime.repos,
            registry=runtime.registry,
            execution_service=runtime.execution_service,
            conversation_id="conv_scope_test",
        )
        outcome = await tool.handler({"url": "http://8.8.8.8/"}, ctx)
        assert outcome.is_error
        assert "授权范围" in outcome.content
    finally:
        await runtime.close()
