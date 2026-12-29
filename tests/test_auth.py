"""登录鉴权测试：配置 / 密码哈希 / 会话 / 限流 / 中间件闸门 / 前端静态接线。

不启动 Runtime（鉴权与业务无关）：用 httpx.ASGITransport 直接打 create_app(config)。
既有业务测试在 conftest 里默认关闭鉴权；这里显式启用并逐项验证。
"""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest

from ctfagent.app import create_app
from ctfagent.auth import COOKIE_NAME, AuthManager, hash_password, verify_password
from ctfagent.config import AppConfig, AuthConfig

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB = REPO_ROOT / "web"
PASSWORD = "excalibur-2026"


def make_config(tmp_path: Path, **auth_overrides) -> AppConfig:
    """启用鉴权的配置：config_path 指向临时目录，避免写脏真实配置文件。"""
    auth_kwargs = {"enabled": True, "username": "admin", "password": ""}
    auth_kwargs.update(auth_overrides)
    auth = AuthConfig(**auth_kwargs)
    return AppConfig(project_root=REPO_ROOT, db_path=str(tmp_path / "ctfagent.db"), auth=auth,
                     config_path=tmp_path / "config.yaml")


def make_client(config: AppConfig) -> httpx.AsyncClient:
    app = create_app(config)
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def read_web(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 密码哈希
# ---------------------------------------------------------------------------
def test_hash_password_roundtrip():
    stored = hash_password(PASSWORD, iterations=1000)
    assert stored.startswith("pbkdf2_sha256$")
    assert PASSWORD not in stored
    assert verify_password(PASSWORD, stored) is True
    assert verify_password("wrong-password", stored) is False
    assert verify_password("", stored) is False
    # 同一密码两次哈希加盐不同
    assert hash_password(PASSWORD, iterations=1000) != stored


def test_verify_password_accepts_plaintext_and_rejects_garbage():
    assert verify_password(PASSWORD, PASSWORD) is True
    assert verify_password("nope", PASSWORD) is False
    assert verify_password(PASSWORD, "") is False
    assert verify_password(PASSWORD, "pbkdf2_sha256$not-a-number$aa$bb") is False
    assert verify_password(PASSWORD, "pbkdf2_sha256$1000$zz$zz") is False


# ---------------------------------------------------------------------------
# AuthManager：会话与限流（假时钟）
# ---------------------------------------------------------------------------
def test_session_expiry_and_revoke():
    now = [1000.0]
    manager = AuthManager(AuthConfig(enabled=True, username="admin", password=PASSWORD, session_ttl_hours=1),
                          clock=lambda: now[0])
    session = manager.create_session("admin")
    assert manager.get_session(session.token) is not None
    now[0] += 3601
    assert manager.get_session(session.token) is None
    session2 = manager.create_session("admin")
    manager.revoke(session2.token)
    assert manager.get_session(session2.token) is None


def test_login_lockout_uses_fake_clock():
    now = [1000.0]
    manager = AuthManager(
        AuthConfig(enabled=True, username="admin", password=PASSWORD, max_failed_attempts=3, lockout_minutes=1),
        clock=lambda: now[0],
    )
    for _ in range(2):
        with pytest.raises(Exception) as exc:
            manager.login("admin", "wrong", client="1.2.3.4")
        assert getattr(exc.value, "status_code", None) == 401
    # 第 3 次失败触发锁定
    with pytest.raises(Exception) as exc:
        manager.login("admin", "wrong", client="1.2.3.4")
    assert getattr(exc.value, "status_code", None) == 429
    # 锁定期内即使密码正确也拒绝
    with pytest.raises(Exception) as exc:
        manager.login("admin", PASSWORD, client="1.2.3.4")
    assert getattr(exc.value, "status_code", None) == 429
    # 另一个来源地址不受影响
    assert manager.login("admin", PASSWORD, client="5.6.7.8").username == "admin"
    # 锁定到期后恢复
    now[0] += 61
    assert manager.login("admin", PASSWORD, client="1.2.3.4").username == "admin"


# ---------------------------------------------------------------------------
# 中间件闸门与鉴权接口
# ---------------------------------------------------------------------------
async def test_bootstrap_status_and_public_assets(tmp_path: Path):
    config = make_config(tmp_path)
    async with make_client(config) as client:
        status = (await client.get("/api/auth/status")).json()
        assert status["enabled"] is True
        assert status["bootstrap"] is True
        assert status["authenticated"] is False
        assert status["username"] == "admin"

        # 未登录：API 401，页面 302 到 /login，静态资源与登录页放行
        assert (await client.get("/api/health")).status_code == 401
        assert (await client.get("/api/config")).status_code == 401
        page = await client.get("/", follow_redirects=False)
        assert page.status_code == 302
        assert page.headers["location"] == "/login?next=/"
        deep = await client.get("/min.html?x=1", follow_redirects=False)
        assert deep.status_code == 302
        assert deep.headers["location"] == "/login?next=/min.html?x=1"

        login_page = await client.get("/login")
        assert login_page.status_code == 200
        assert "scene-canvas" in login_page.text
        # 标题统一为「登录控制台」；不展示副标题与顶栏品牌元素
        assert "登录控制台" in login_page.text
        assert "执剑者" not in login_page.text
        assert "湖中剑工作台" not in login_page.text
        assert "signin-bar-brand" not in login_page.text
        assert "ACCESS GATE" not in login_page.text
        assert (await client.get("/login.html")).status_code == 200
        assert (await client.get("/css/login.css")).status_code == 200
        assert (await client.get("/js/login.js")).status_code == 200
        assert (await client.get("/js/login-scene.js")).status_code == 200
        assert (await client.get("/vendor/three.module.min.js")).status_code == 200
        # API 文档同样要求登录
        assert (await client.get("/docs")).status_code == 401


async def test_setup_creates_admin_persists_hash_and_signs_in(tmp_path: Path):
    config = make_config(tmp_path)
    async with make_client(config) as client:
        # 弱密码被拒绝
        weak = await client.post("/api/auth/setup", json={"username": "admin", "password": "short"})
        assert weak.status_code == 422
        assert "8" in weak.json()["detail"]

        res = await client.post("/api/auth/setup", json={"username": "admin", "password": PASSWORD})
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True and body["username"] == "admin" and body["persisted"] is True
        cookie = res.headers.get("set-cookie", "")
        assert COOKIE_NAME in cookie
        assert "HttpOnly" in cookie
        assert "samesite=lax" in cookie.lower()
        assert COOKIE_NAME in res.cookies

        # 密码只以 PBKDF2 哈希落盘，明文不出现
        saved = (tmp_path / "config.yaml").read_text(encoding="utf-8")
        assert "pbkdf2_sha256$" in saved
        assert PASSWORD not in saved

        # 已登录：API 与页面都可访问，/login 反向重定向回工作台
        assert (await client.get("/api/health")).status_code == 200
        assert (await client.get("/", follow_redirects=False)).status_code == 200
        assert (await client.get("/api/auth/me")).json()["username"] == "admin"
        back = await client.get("/login?next=/projects", follow_redirects=False)
        assert back.status_code == 302 and back.headers["location"] == "/projects"
        unsafe = await client.get("/login?next=https://evil.example", follow_redirects=False)
        assert unsafe.status_code == 302 and unsafe.headers["location"] == "/"

        # 已初始化后再次 setup 被拒绝
        again = await client.post("/api/auth/setup", json={"username": "root", "password": "another-password"})
        assert again.status_code == 409


async def test_login_logout_flow_with_configured_password(tmp_path: Path):
    config = make_config(tmp_path, password=PASSWORD)
    async with make_client(config) as client:
        status = (await client.get("/api/auth/status")).json()
        assert status["bootstrap"] is False

        bad = await client.post("/api/auth/login", json={"username": "admin", "password": "wrong-pass"})
        assert bad.status_code == 401
        assert bad.json()["detail"] == "用户名或密码错误"
        assert COOKIE_NAME not in bad.cookies

        ok = await client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        assert ok.status_code == 200
        assert ok.json()["username"] == "admin"
        assert COOKIE_NAME in ok.cookies
        assert (await client.get("/api/health")).status_code == 200

        out = await client.post("/api/auth/logout")
        assert out.status_code == 200
        assert (await client.get("/api/health")).status_code == 401
        assert (await client.get("/api/auth/me")).status_code == 401


async def test_login_lockout_over_http(tmp_path: Path):
    config = make_config(tmp_path, password=PASSWORD, max_failed_attempts=2, lockout_minutes=1)
    app = create_app(config)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/api/auth/login", json={"username": "admin", "password": "bad"})
        assert first.status_code == 401
        second = await client.post("/api/auth/login", json={"username": "admin", "password": "bad"})
        assert second.status_code == 429
        assert int(second.headers["retry-after"]) > 0
        assert "锁定" in second.json()["detail"]
        # 锁定期内正确密码同样被拒
        blocked = await client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
        assert blocked.status_code == 429


async def test_disabled_auth_passes_through(tmp_path: Path):
    config = make_config(tmp_path, enabled=False)
    async with make_client(config) as client:
        status = (await client.get("/api/auth/status")).json()
        assert status["enabled"] is False
        assert status["authenticated"] is True
        assert status["bootstrap"] is False
        assert (await client.get("/api/health")).status_code == 200
        assert (await client.get("/", follow_redirects=False)).status_code == 200
        # 鉴权关闭时登录接口不签发会话，也不会报错
        res = await client.post("/api/auth/login", json={"username": "admin", "password": "whatever"})
        assert res.status_code == 200 and res.json()["enabled"] is False


def test_public_config_never_exposes_auth_section(tmp_path: Path):
    config = make_config(tmp_path, password=PASSWORD)
    assert "auth" not in config.public_dict()
    assert "auth:" in config.to_yaml()
    assert "password" in config.to_yaml()


# ---------------------------------------------------------------------------
# 前端静态接线（按项目惯例做静态检查）
# ---------------------------------------------------------------------------
def test_login_page_structure():
    html = read_web("login.html")
    for needle in (
        'id="scene-canvas"',
        'id="login-form"',
        'id="username"',
        'id="password"',
        'id="password2"',
        'id="theme-toggle"',
        'id="toggle-password"',
        'id="form-error"',
        'id="submit-btn"',
        'id="form-tag"',
        'type="importmap"',
        "/vendor/three.module.min.js",
        "/js/login.js",
        "/css/login.css",
    ):
        assert needle in html, f"login.html 缺少 {needle}"
    # 首屏前确定主题，避免闪白
    assert "excalibur.login.theme" in html
    # 不展示场景幕名、时间进度与竖排题签
    for unwanted in (
        'id="scene-rail"', 'id="scene-timecode"', 'class="signin-rail"',
        'signin-stage-caption', '群山 →', '28s LOOP',
    ):
        assert unwanted not in html, f"login.html 不应包含 {unwanted}"


def test_login_js_wires_auth_endpoints_and_scene():
    js = read_web("js/login.js")
    for needle in (
        "/api/auth/status",
        "/api/auth/login",
        "/api/auth/setup",
        "./login-scene.js",
        "mountExcaliburScene",
        "prefers-reduced-motion",
        "readNext",
        "登录控制台",
        "submit: '登录'",
    ):
        assert needle in js, f"login.js 缺少 {needle}"
    assert "初次相见，请铸下密钥" not in js
    assert "铸下密钥并进入" not in js


def test_login_scene_implements_static_line_bg_with_particle_swarm():
    scene = read_web("js/login-scene.js")
    for needle in ("mountExcaliburScene", "reducedMotion", "AdditiveBlending", "NormalBlending",
                   "webglcontextlost", "ridgeY", "cylPos", "CAM_KEYS", "setMood", "pulse", "seek",
                   "ACTS", "IGNITE_START", "DISSOLVE_START", "STILL_T",
                   "beacons", "buildings", "updateParticles",
                   # 静态线条背景：铺满全屏的群山与城市，仅整体淡入淡出
                   "createLineBg", "LineSegments", "mountainBg", "cityBg", "uOpacity", "updateBackground",
                   "paintBg", "M_LAYERS", "mountainLayers", "mountainSegs", "citySegs",
                   # 唯一动态层：纯点粒子群（含 EXCALIBUR 单词汇聚）
                   "THREE.Points", "mainCloud", "ridgeState", "cityState", "wordState",
                   "ridgeAnchors", "parts", "wordCells", "WORD_START", "login-word-data.js"):
        assert needle in scene, f"login-scene.js 缺少 {needle}"
    # 背景为静态绘制线条，不得有逐帧运动线段 / 泛光管线
    for unwanted in ("createLineCloud", "wireCloud", "instCloud", "streamCloud",
                     "UnrealBloom", "brightPass", "blurPass", "glowStrength"):
        assert unwanted not in scene, f"login-scene.js 不应包含 {unwanted}"
    # 内部编排顺序：沿脊 → 入城 → 蔓延 → 拼字 → 成剑 → 归山（不在页面展示）
    order = [scene.index(f"name: '{name}'") for name in ("沿脊", "入城", "蔓延", "拼字", "成剑", "归山")]
    assert order == sorted(order)


def test_word_data_defines_excalibur_glyphs():
    data = read_web("js/login-word-data.js")
    assert "export const WORD = 'EXCALIBUR'" in data
    assert "export const WORD_GLYPHS" in data
    for letter in "EXCALIBUR":
        assert f"{letter}: [" in data, f"WORD_GLYPHS 缺少字母 {letter}"
    assert "WORD_COLS = 5" in data
    assert "WORD_ROWS = 7" in data


def test_logo_data_matches_pixel_grid():
    data = read_web("js/login-logo-data.js")
    assert "export const LOGO_GRID" in data
    assert "export const LOGO_PALETTE" in data
    rows = [line.strip().strip(",").strip("'") for line in data.splitlines()
            if line.strip().startswith("'") and line.strip().endswith("',")
            and set(line.strip().strip(",").strip("'")) <= set("BCWskROYGP.")]
    assert len(rows) == 32
    assert all(len(row) == 32 for row in rows)
    cells = sum(1 for row in rows for ch in row if ch != ".")
    assert cells == 472
    for cls in set(ch for row in rows for ch in row if ch != "."):
        assert f"{cls}: [" in data, f"LOGO_PALETTE 缺少类别 {cls}"
    # 高还原度：逐像素精确 RGB（472 像素 × 6 hex = 2832 字符），与 logo.png 完全一致
    import re
    from PIL import Image
    assert "export const LOGO_RGB_HEX" in data
    assert "export function logoPixelRGB" in data
    hex_block = re.search(r"export const LOGO_RGB_HEX = \[(.*?)\]\.join", data, re.S).group(1)
    hexstr = "".join(re.findall(r"'([0-9a-f]{6,})'", hex_block))
    assert len(hexstr) == 472 * 6
    logo_path = Path(__file__).resolve().parent.parent / "web" / "logo.png"
    im = Image.open(logo_path).convert("RGBA")
    pixels = [im.getpixel((x, y)) for y in range(32) for x in range(32) if im.getpixel((x, y))[3] > 0]
    assert len(pixels) == 472
    for i, px in enumerate(pixels):
        assert "%02x%02x%02x" % px[:3] == hexstr[i * 6:i * 6 + 6], f"第 {i} 像素 RGB 不一致"

    scene = read_web("js/login-scene.js")
    for needle in ("logoPixelRGB", "LOGO_THICK", "ridge", "spinBlade", "spinTmp",
                   "lr0", "logo 3D 点"):
        assert needle in scene, f"login-scene.js 3D 粒子成剑缺少 {needle}"
    # 上一版柔光粒子样式：无方形实心像素分支
    assert "uSquare" not in scene
    assert "squareMix" not in scene


def test_no_retro_theme_and_login_theme_sync():
    # 删除复古主题：仅保留 light / dark 两套
    theme_js = read_web("js/theme.js")
    assert "var THEMES = ['light', 'dark'];" in theme_js
    assert "retro" not in theme_js
    css = read_web("css/style.css")
    assert '[data-theme="retro"]' not in css
    assert "retro" not in css
    index = read_web("index.html")
    assert "retro" not in index
    min_html = read_web("min.html")
    assert "retro" not in min_html
    assert "var themes = ['light', 'dark'];" in min_html
    app_js = read_web("js/app.js")
    assert "retro" not in app_js
    console_scene = read_web("js/console-scene.js")
    assert "retro" not in console_scene

    # 项目启动默认暗色（登录页与面板一致）
    login_html = read_web("login.html")
    assert '<html lang="zh-CN" data-theme="dark">' in login_html
    assert "var theme = 'dark';" in login_html

    # 登录成功 / 切换主题 / 退出登录时双向同步 ctfa.theme 与 excalibur.login.theme
    login_js = read_web("js/login.js")
    assert "const CONSOLE_THEME_KEY = 'ctfa.theme';" in login_js
    assert "function syncConsoleTheme" in login_js
    assert "window.localStorage.setItem(CONSOLE_THEME_KEY, name);" in login_js
    assert "window.localStorage.setItem(THEME_KEY, name);" in login_js
    assert login_js.count("syncConsoleTheme();") >= 3

    # 主控制台主题预置优先读 ctfa.theme，回退 excalibur.login.theme，缺省暗色
    assert "excalibur.login.theme" in index
    assert "var themes = ['light', 'dark'];" in index
    assert "? stored : 'dark';" in index


def test_workbench_handles_401_and_shows_logout():
    api = read_web("js/api.js")
    assert "function redirectToLogin" in api
    assert "res.status === 401" in api
    assert "'/api/auth/logout'" in api
    index = read_web("index.html")
    assert 'id="auth-chip"' in index
    assert 'id="btn-logout"' in index
    app_js = read_web("js/app.js")
    assert "function loadAuth" in app_js
    assert "function logout" in app_js
    assert "loadAuth();" in app_js


def test_login_scene_forge_keeps_city_bg_and_tames_particles():
    scene = read_web("js/login-scene.js")
    # 成剑时副粒子保留为 3D 背面层（压暗 + 渐隐），避免双粒子重叠加色过曝
    assert "const twin = i % PER_CELL === 1" in scene
    assert "twinFade" in scene
    # 成剑/定帧阶段保留柔和城市线条背景（FORGE_BG），不是纯黑
    assert "FORGE_BG" in scene
    assert "DISSOLVE_START" in scene
    # 建筑错落负基底，消除成剑低机位下的贯通地平线
    assert "const y0 =" in scene


def test_console_scene_wires_themed_dynamic_background():
    scene = read_web("js/console-scene.js")
    for needle in ("mountConsoleScene", "THREE.LineSegments", "THREE.Points",
                   "light", "dark", "MutationObserver", "data-theme",
                   "prefers-reduced-motion", "setTheme"):
        assert needle in scene, f"console-scene.js 缺少 {needle}"
    assert "retro" not in scene
    index = read_web("index.html")
    assert 'id="console-scene-canvas"' in index
    assert "mountConsoleScene" in index
    assert 'type="importmap"' in index
    css = read_web("css/style.css")
    assert "#console-scene-canvas" in css
    # 两侧可折叠栏 + 顶栏 + 主区透出动态背景（半透明磨砂令牌）
    assert "--bg-glass" in css
    assert "backdrop-filter: blur" in css
    for sel in (".sidebar-left", ".sidebar-right", ".topbar", ".main"):
        assert sel in css


def test_login_css_uses_tokens_for_both_themes():
    css = read_web("css/login.css")
    assert ':root[data-theme="dark"]' in css
    assert ':root[data-theme="light"]' in css
    assert "@media (prefers-reduced-motion: reduce)" in css
    assert "@media (max-width: 1023px)" in css
    # 无外部字体/图标依赖（与项目「零外部资源」约定一致）
    assert "@import" not in css
    assert "http://" not in css and "https://" not in css
