"""主题一致性静态断言：默认暗色、登录页与面板共享主题存储。"""

from __future__ import annotations

from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web"


def test_default_theme_is_dark():
    theme_js = (WEB / "js" / "theme.js").read_text(encoding="utf-8")
    assert "var DEFAULT_THEME = 'dark';" in theme_js
    index = (WEB / "index.html").read_text(encoding="utf-8")
    assert "? stored : 'dark';" in index
    login = (WEB / "login.html").read_text(encoding="utf-8")
    assert '<html lang="zh-CN" data-theme="dark">' in login
    assert "var theme = 'dark';" in login
    assert 'content="#050609"' in login


def test_login_page_reads_console_theme_first():
    login = (WEB / "login.html").read_text(encoding="utf-8")
    script = login[login.index("<script>"):login.index("</script>")]
    assert "getItem('ctfa.theme')" in script
    assert "getItem('excalibur.login.theme')" in script
    assert script.index("getItem('ctfa.theme')") < script.index("getItem('excalibur.login.theme')")


def test_console_and_login_persist_both_keys():
    theme_js = (WEB / "js" / "theme.js").read_text(encoding="utf-8")
    assert "var LOGIN_KEY = 'excalibur.login.theme';" in theme_js
    assert "global.localStorage.setItem(KEY, name);" in theme_js
    assert "global.localStorage.setItem(LOGIN_KEY, name);" in theme_js

    login_js = (WEB / "js" / "login.js").read_text(encoding="utf-8")
    sync = login_js[login_js.index("function syncConsoleTheme"):login_js.index("function applyTheme")]
    assert "CONSOLE_THEME_KEY, name" in sync
    assert "THEME_KEY, name" in sync
