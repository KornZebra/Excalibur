"""P1-2 可编程自定义工具（runner: python / bash / http）测试。

覆盖：配方校验（parse_recipe / check_availability）、YAML 加载、
ExecutionService 三类运行器执行（脚本参数经 ``CTFA_ARG_*`` 环境变量注入、
HTTP 复用 observe_http 逐跳留痕）、管理接口透传（POST /api/tools）。
"""

from __future__ import annotations

import json
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from ctfagent.tools.context import ToolContext
from ctfagent.tools.execution_service import ExecutionService
from ctfagent.tools.yaml_loader import (
    RecipeError,
    check_availability,
    load_recipe_file,
    load_yaml_tools,
    make_tool_definition,
    parse_recipe,
)


# ---------------------------------------------------------------------------
# 配方校验
# ---------------------------------------------------------------------------
def test_parse_recipe_rejects_python_runner_without_script() -> None:
    with pytest.raises(RecipeError, match="script"):
        parse_recipe({"name": "bad_py", "runner": "python"})


def test_parse_recipe_rejects_http_runner_without_url() -> None:
    with pytest.raises(RecipeError, match="http.url"):
        parse_recipe({"name": "bad_http", "runner": "http"})


def test_parse_recipe_rejects_unknown_runner() -> None:
    with pytest.raises(RecipeError, match="不支持的 runner"):
        parse_recipe({"name": "bad_runner", "runner": "perl", "command": "perl {{x}}"})


def test_parse_recipe_accepts_programmable_runners() -> None:
    bash = parse_recipe({"name": "probe_bash", "runner": "bash", "script": "echo hi"})
    assert bash.runner == "bash" and "echo hi" in bash.script
    http = parse_recipe(
        {
            "name": "probe_http",
            "runner": "http",
            "http": {"url": "http://127.0.0.1:9/get", "method": "GET"},
        }
    )
    assert http.runner == "http" and http.http["url"].endswith("/get")
    # runner 缺省回退 command；缺 command 仍报错
    with pytest.raises(RecipeError, match="缺少 command"):
        parse_recipe({"name": "no_command"})


def test_check_availability_allows_programmable_runners(tmp_path: Path) -> None:
    """python/bash/http 运行器不做本机二进制探测，直接可用。"""
    for runner, body in (
        ("python", {"script": "print(1)"}),
        ("bash", {"script": "echo 1"}),
        ("http", {"http": {"url": "http://127.0.0.1/x"}}),
    ):
        data: dict[str, Any] = {"name": f"avail_{runner}", "runner": runner, **body}
        ok, reason = check_availability(parse_recipe(data), project_root=tmp_path)
        assert ok, reason


# ---------------------------------------------------------------------------
# YAML 加载
# ---------------------------------------------------------------------------
_PY_SCRIPT = 'import os\nprint("PY_OK=" + os.environ.get("CTFA_ARG_TOKEN", "MISSING"))\n'


def test_load_yaml_tools_python_runner(tmp_path: Path) -> None:
    tools_dir = tmp_path / "tools_yaml"
    tools_dir.mkdir()
    (tools_dir / "probe_py.yaml").write_text(
        "\n".join(
            [
                "name: probe_py",
                "short_description: 探针脚本",
                "runner: python",
                "script: |",
                *[f"  {line}" for line in _PY_SCRIPT.splitlines()],
                "parameters:",
                "  - name: token",
                "    type: string",
                "    required: true",
                "",
            ]
        ),
        encoding="utf-8",
    )
    # 非法配方不拖垮整体加载
    (tools_dir / "bad_http.yaml").write_text(
        "name: bad_http\nshort_description: 坏配方\nrunner: http\n", encoding="utf-8"
    )

    tools, errors = load_yaml_tools(tools_dir, project_root=tmp_path)
    assert any("http.url" in e for e in errors)
    tool = next(t for t in tools if t.name == "probe_py")
    assert tool.source == "yaml"
    recipe = tool.metadata["recipe"]
    assert recipe.runner == "python" and "CTFA_ARG_TOKEN" in recipe.script


# ---------------------------------------------------------------------------
# ExecutionService 执行
# ---------------------------------------------------------------------------
async def _make_ctx(runtime: Any, tmp_path: Path) -> ToolContext:
    return ToolContext(
        config=runtime.config,
        repos=runtime.repos,
        registry=runtime.registry,
        execution_service=runtime.execution_service,
        conversation_id="conv_p12_test",
        workspace=tmp_path / "ws",
    )


async def test_execute_python_runner_injects_env_args(tmp_path) -> None:
    from .conftest import FakeModel, build_runtime

    runtime = await build_runtime(tmp_path, FakeModel())
    try:
        ws = tmp_path / "ws"
        ctx = await _make_ctx(runtime, tmp_path)
        recipe = parse_recipe(
            {
                "name": "probe_py_run",
                "runner": "python",
                "script": _PY_SCRIPT,
            }
        )
        tool = make_tool_definition(recipe, project_root=runtime.config.project_root, origin="custom")
        service: ExecutionService = runtime.execution_service
        outcome = await service.execute_tool(tool, {"token": "v1.2"}, ctx)
        assert not outcome.is_error, outcome.content
        assert "PY_OK=v1.2" in outcome.content
        # 脚本隔离落盘到工作区 .custom_tools/
        assert (ws / ".custom_tools" / "probe_py_run.py").is_file()
    finally:
        await runtime.close()


@pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform == "win32",
    reason="Windows 下 bash 解释器（Git Bash/WSL bash）路径语义不一致；bash runner 目标环境为 POSIX/WSL 部署",
)
async def test_execute_bash_runner(tmp_path) -> None:
    from .conftest import FakeModel, build_runtime

    runtime = await build_runtime(tmp_path, FakeModel())
    try:
        ctx = await _make_ctx(runtime, tmp_path)
        recipe = parse_recipe(
            {
                "name": "probe_bash_run",
                "runner": "bash",
                "script": 'echo "BASH_OK=$CTFA_ARG_TOKEN"\n',
            }
        )
        tool = make_tool_definition(recipe, project_root=runtime.config.project_root, origin="custom")
        outcome = await runtime.execution_service.execute_tool(tool, {"token": "b12"}, ctx)
        assert not outcome.is_error, outcome.content
        assert "BASH_OK=b12" in outcome.content
    finally:
        await runtime.close()


class _ProbeHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server 约定
        payload = json.dumps(
            {"ok": True, "path": self.path, "probe": self.headers.get("X-Probe", "")}
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: Any) -> None:  # 静默测试日志
        pass


async def test_execute_http_runner_records_traffic(tmp_path) -> None:
    from .conftest import FakeModel, build_runtime

    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProbeHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runtime = await build_runtime(tmp_path, FakeModel())
        try:
            ws = tmp_path / "ws"
            ctx = await _make_ctx(runtime, tmp_path)
            recipe = parse_recipe(
                {
                    "name": "probe_http_run",
                    "runner": "http",
                    "http": {
                        "url": f"http://127.0.0.1:{port}/api/{{section}}?k={{token}}",
                        "method": "GET",
                        "headers": {"X-Probe": "{token}"},
                    },
                }
            )
            tool = make_tool_definition(
                recipe, project_root=runtime.config.project_root, origin="custom"
            )
            outcome = await runtime.execution_service.execute_tool(
                tool, {"section": "v1", "token": "t12"}, ctx
            )
            assert not outcome.is_error, outcome.content
            result = json.loads(outcome.content)
            assert result["status"] == 200
            assert result["exchangeId"]
            assert result["recordedHops"] == 1
            assert "/api/v1?k=t12" in result["finalUrl"]
            assert "t12" in result["bodyPreview"]
            # 逐跳留痕：流量库落盘到工作区 .traffic/
            traffic_dir = ws / ".traffic"
            assert traffic_dir.is_dir() and any(traffic_dir.iterdir())
        finally:
            await runtime.close()
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 管理接口透传
# ---------------------------------------------------------------------------
async def test_admin_api_create_and_reload_python_tool(tmp_path, monkeypatch) -> None:
    from .conftest import FakeModel, build_runtime

    runtime = await build_runtime(tmp_path, FakeModel())
    try:
        from ctfagent.api import routes_admin

        # 工具目录指向 tmp，避免污染真实仓库
        monkeypatch.setattr(routes_admin, "_tools_root", lambda config: tmp_path / "tools")

        import httpx

        from ctfagent.app import create_app

        app = create_app(runtime.config)
        app.state.runtime = runtime
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            # 缺 script → 422
            resp = await ac.post(
                "/api/tools",
                json={"name": "api_py_tool", "runner": "python", "short_description": "x"},
            )
            assert resp.status_code == 422

            resp = await ac.post(
                "/api/tools",
                json={
                    "name": "api_py_tool",
                    "runner": "python",
                    "script": _PY_SCRIPT,
                    "short_description": "接口创建的 python 工具",
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["ok"] is True, body

            # 重载后注册表中 recipe 保留 runner
            tool = runtime.registry.get("api_py_tool")
            assert tool is not None
            assert tool.metadata["recipe"].runner == "python"
            assert tool.metadata["recipe"].script.strip() == _PY_SCRIPT.strip()
    finally:
        await runtime.close()


def test_load_recipe_file_roundtrip(tmp_path: Path) -> None:
    """load_recipe_file 读回 YAML 时保留 runner/script/http 字段。"""
    import yaml as _yaml

    path = tmp_path / "roundtrip.yaml"
    path.write_text(
        _yaml.safe_dump(
            {
                "name": "roundtrip_http",
                "short_description": "回读测试",
                "runner": "http",
                "http": {"url": "http://127.0.0.1:9/x", "method": "POST", "body": "a=1"},
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    recipe = load_recipe_file(path)
    assert recipe.runner == "http"
    assert recipe.http["method"] == "POST" and recipe.http["body"] == "a=1"
