/* ============================================================================
 * theme.js — 主题系统（U1）
 * ----------------------------------------------------------------------------
 * 两套主题：
 *   dark   暗色（默认，与登录页默认主题一致）
 *   light  明亮
 * 约定：
 *   - 颜色唯一来源是 css/style.css 里的设计变量，本文件只切换 <html data-theme>；
 *   - 选择持久化在 localStorage['ctfa.theme']，并同步到 'excalibur.login.theme'
 *     供登录页读取，保证退出登录或会话过期回到登录页时主题仍然一致；
 *   - 切换即时生效，无需刷新。
 * 为了避免首屏闪白/闪暗，index.html 的 <head> 里有一小段内联脚本先行设置属性。
 * ========================================================================== */
(function (global) {
  'use strict';

  var CTFA = (global.CTFA = global.CTFA || {});
  var doc = global.document;

  var KEY = 'ctfa.theme';
  var LOGIN_KEY = 'excalibur.login.theme';
  var THEMES = ['light', 'dark'];
  var LABELS = { light: '明亮', dark: '暗色' };
  var DEFAULT_THEME = 'dark';

  /** 默认暗色，与登录页默认主题一致；不因系统明暗覆盖用户已选主题。 */
  function systemTheme() {
    return DEFAULT_THEME;
  }

  function stored() {
    try {
      var value = global.localStorage.getItem(KEY)
        || global.localStorage.getItem(LOGIN_KEY);
      return THEMES.indexOf(value) >= 0 ? value : null;
    } catch (err) {
      return null;
    }
  }

  function current() {
    var attr = doc.documentElement.getAttribute('data-theme');
    return THEMES.indexOf(attr) >= 0 ? attr : systemTheme();
  }

  function apply(theme, persist) {
    var name = THEMES.indexOf(theme) >= 0 ? theme : DEFAULT_THEME;
    doc.documentElement.setAttribute('data-theme', name);
    var meta = doc.querySelector('meta[name="color-scheme"]');
    if (meta) {
      meta.setAttribute('content', name === 'light' ? 'light' : 'dark');
    }
    if (persist) {
      try {
        global.localStorage.setItem(KEY, name);
        global.localStorage.setItem(LOGIN_KEY, name);
      } catch (err) { /* ignore */ }
    }
    renderSwitcher();
    return name;
  }

  /** 渲染主题切换控件（顶栏右侧，明亮 / 暗色二选一）。 */
  function renderSwitcher() {
    var host = doc.getElementById('theme-switch');
    if (!host) return;
    var active = current();
    if (host.getAttribute('data-active') !== active || !host.childNodes.length) {
      host.setAttribute('data-active', active);
      host.textContent = '';
      THEMES.forEach(function (name) {
        var btn = doc.createElement('button');
        btn.type = 'button';
        btn.textContent = LABELS[name];
        btn.title = '切换到' + LABELS[name] + '主题';
        btn.setAttribute('data-theme-option', name);
        btn.setAttribute('aria-pressed', String(name === active));
        if (name === active) btn.className = 'on';
        btn.addEventListener('click', function () {
          apply(name, true);
          if (CTFA.timeline && CTFA.timeline.notice) {
            CTFA.timeline.notice('主题已切换：' + LABELS[name], 'info');
          }
        });
        host.appendChild(btn);
      });
    }
  }

  function init() {
    apply(current(), false);
    renderSwitcher();
  }

  CTFA.theme = {
    THEMES: THEMES,
    LABELS: LABELS,
    init: init,
    current: current,
    apply: apply,
    set: function (name) { return apply(name, true); },
    /** 两态循环：明亮 ↔ 暗色 */
    toggle: function () {
      var idx = THEMES.indexOf(current());
      return apply(THEMES[(idx + 1) % THEMES.length], true);
    }
  };
})(window);