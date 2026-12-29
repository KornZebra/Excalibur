/* ============================================================================
 * login.js — 登录页交互（ES Module）
 * ----------------------------------------------------------------------------
 * - 先问 /api/auth/status：鉴权关闭 → 直接进工作台；未设密码 → 初始化管理员；否则 → 登录；
 * - 表单提交走 /api/auth/setup 或 /api/auth/login，成功后跳回 next（只允许站内相对路径）；
 * - 多场景线框汇聚动画（login-scene.js）：森林山脊 / 城市建筑 / 精密仪器共同汇聚成 logo；
 *     · 输入聚焦时放慢（focus），提交中加速（busy），按键 / 失败 / 成功触发脉冲；
 * - 场景加载失败或 WebGL 不可用时降级为 CSS 静态海报，表单逻辑不受影响。
 * ========================================================================== */

const root = document.documentElement;
const $ = (id) => document.getElementById(id);

const els = {
  signin: $('signin'),
  canvas: $('scene-canvas'),
  themeToggle: $('theme-toggle'),
  form: $('login-form'),
  tag: $('form-tag'),
  title: $('form-title'),
  username: $('username'),
  password: $('password'),
  password2: $('password2'),
  fieldConfirm: $('field-confirm'),
  passwordHint: $('password-hint'),
  togglePassword: $('toggle-password'),
  capsHint: $('caps-hint'),
  error: $('form-error'),
  submit: $('submit-btn'),
  submitLabel: $('submit-label'),
  sessionNote: $('session-note'),
};

const THEME_KEY = 'excalibur.login.theme';
const CONSOLE_THEME_KEY = 'ctfa.theme';
const MIN_PASSWORD = 8;
const MODE_COPY = {
  login: {
    tag: '<b>01</b>ACCESS',
    title: '登录控制台',
    submit: '进入工作台',
    busy: '正在核验…',
    done: '身份确认，正在进入…',
  },
  setup: {
    tag: '<b>00</b>ACCESS',
    title: '登录控制台',
    submit: '登录',
    busy: '正在核验…',
    done: '身份确认，正在进入…',
  },
};

let scene = null;
let mode = 'login';
let busy = false;

/* ------------------------------- 工具函数 ------------------------------- */

/** 只接受站内相对路径，避免开放重定向（与后端 _safe_next 保持一致）。 */
function readNext() {
  let raw = '';
  try {
    raw = new URLSearchParams(window.location.search).get('next') || '';
  } catch (err) {
    raw = '';
  }
  if (!raw || raw[0] !== '/' || raw.startsWith('//') || raw.startsWith('/login')) return '/';
  return raw;
}

function wait(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/* ------------------------------- 主题切换 ------------------------------- */

function currentTheme() {
  return root.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
}

/** 将当前主题双向同步到面板与登录页存储，保证登录、退出登录时主题一致。 */
function syncConsoleTheme() {
  try {
    var name = currentTheme();
    window.localStorage.setItem(CONSOLE_THEME_KEY, name);
    window.localStorage.setItem(THEME_KEY, name);
  } catch (err) {
    /* ignore */
  }
}

function applyTheme(theme, persist) {
  const name = theme === 'light' ? 'light' : 'dark';
  root.setAttribute('data-theme', name);
  const dark = name === 'dark';
  if (els.themeToggle) {
    const label = dark ? '切换到浅色模式' : '切换到深色模式';
    els.themeToggle.setAttribute('aria-label', label);
    els.themeToggle.title = label;
  }
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', dark ? '#050609' : '#e2e7ee');
  if (persist) {
    try {
      window.localStorage.setItem(THEME_KEY, name);
    } catch (err) {
      /* ignore */
    }
    syncConsoleTheme();
  }
  if (scene) scene.setTheme(name);
}

/* ------------------------------- 场景接线 ------------------------------- */

function mountScene() {
  const reduced = Boolean(
    window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches
  );
  const fallback = () => {
    if (els.signin) els.signin.dataset.stage = 'fallback';
  };
  import('./login-scene.js')
    .then((mod) => {
      try {
        scene = mod.mountExcaliburScene(els.canvas, {
          reducedMotion: reduced,
          onLost: fallback,
        });
      } catch (err) {
        scene = null;
      }
      if (!scene) {
        fallback();
        return;
      }
      // 调试句柄：控制台可用 __excaliburScene.seek(t) / pause() / resume() 定格分镜
      window.__excaliburScene = scene;
      scene.setTheme(currentTheme());
      els.signin.dataset.stage = 'live';
      if (document.activeElement && els.form.contains(document.activeElement)) {
        scene.setMood('focus');
      }
    })
    .catch(() => fallback());
}

/* ------------------------------- 错误提示 ------------------------------- */

function clearError() {
  if (!els.error) return;
  els.error.hidden = true;
  els.error.textContent = '';
  els.error.classList.remove('is-shaking');
  document.querySelectorAll('.signin-field.is-invalid').forEach((el) => el.classList.remove('is-invalid'));
}

function showError(message, focusEl) {
  if (!els.error) return;
  els.error.textContent = message;
  els.error.hidden = false;
  els.error.classList.remove('is-shaking');
  void els.error.offsetWidth;
  els.error.classList.add('is-shaking');
  if (focusEl) {
    const field = focusEl.closest ? focusEl.closest('.signin-field') : null;
    if (field) field.classList.add('is-invalid');
    if (typeof focusEl.focus === 'function') {
      focusEl.focus();
      if (typeof focusEl.select === 'function' && focusEl.type !== 'password') focusEl.select();
    }
  }
}

/* ------------------------------- 模式切换 ------------------------------- */

function applyMode(next) {
  mode = next === 'setup' ? 'setup' : 'login';
  const copy = MODE_COPY[mode];
  if (els.signin) els.signin.dataset.mode = mode;
  if (els.tag) els.tag.innerHTML = copy.tag;
  if (els.title) els.title.textContent = copy.title;
  if (els.submitLabel) els.submitLabel.textContent = copy.submit;
  const setup = mode === 'setup';
  if (els.fieldConfirm) els.fieldConfirm.hidden = !setup;
  if (els.passwordHint) els.passwordHint.hidden = !setup;
  if (els.password) els.password.setAttribute('autocomplete', setup ? 'new-password' : 'current-password');
  if (els.password2) els.password2.required = setup;
}

/* ------------------------------- 提交逻辑 ------------------------------- */

function setBusy(next) {
  busy = next;
  if (!els.submit) return;
  els.submit.setAttribute('aria-busy', String(next));
  els.submit.disabled = next;
  const copy = MODE_COPY[mode];
  if (els.submitLabel) els.submitLabel.textContent = next ? copy.busy : copy.submit;
  if (scene) scene.setMood(next ? 'busy' : 'idle');
}

async function submitForm() {
  if (busy) return;
  const username = (els.username.value || '').trim();
  const password = els.password.value || '';
  clearError();

  if (!username) {
    showError('请输入用户名', els.username);
    return;
  }
  if (!password) {
    showError('请输入密码', els.password);
    return;
  }
  if (mode === 'setup') {
    if (password.length < MIN_PASSWORD) {
      showError(`密码至少需要 ${MIN_PASSWORD} 位`, els.password);
      return;
    }
    if (password !== (els.password2.value || '')) {
      showError('两次输入的密码不一致', els.password2);
      return;
    }
  }

  setBusy(true);
  try {
    const endpoint = mode === 'setup' ? '/api/auth/setup' : '/api/auth/login';
    const res = await fetch(endpoint, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    let data = {};
    try {
      data = await res.json();
    } catch (err) {
      data = {};
    }
    if (!res.ok) {
      let detail = data && data.detail;
      if (typeof detail !== 'string' || !detail) {
        detail = res.status === 429 ? '尝试过于频繁，请稍后再试' : '登录失败，请稍后重试';
      }
      const error = new Error(detail);
      error.status = res.status;
      throw error;
    }
    if (scene) scene.pulse('success');
    if (els.submitLabel) els.submitLabel.textContent = MODE_COPY[mode].done;
    await wait(460);
    syncConsoleTheme();
    window.location.replace(readNext());
  } catch (err) {
    setBusy(false);
    if (scene) scene.pulse('error');
    let message = err && err.message ? err.message : '登录失败，请稍后重试';
    if (err && !err.status) message = '无法连接服务，请确认后端已启动后重试';
    showError(message, els.password);
  }
}

/* ------------------------------- 事件绑定 ------------------------------- */

function bindEvents() {
  if (els.themeToggle) {
    els.themeToggle.addEventListener('click', () => {
      const next = currentTheme() === 'dark' ? 'light' : 'dark';
      applyTheme(next, true);
    });
  }

  if (els.togglePassword) {
    els.togglePassword.addEventListener('click', () => {
      const reveal = els.password.type === 'password';
      els.password.type = reveal ? 'text' : 'password';
      els.togglePassword.setAttribute('aria-pressed', String(reveal));
      els.togglePassword.setAttribute('aria-label', reveal ? '隐藏密码' : '显示密码');
      els.togglePassword.textContent = reveal ? '隐藏' : '显示';
      els.password.focus();
    });
  }

  if (els.form) {
    els.form.addEventListener('submit', (event) => {
      event.preventDefault();
      submitForm();
    });
  }

  // 输入框聚焦 → 场景放慢；按键 → 脉冲；失焦 → 恢复节奏
  [els.username, els.password, els.password2].forEach((input) => {
    if (!input) return;
    input.addEventListener('focus', () => {
      if (scene) scene.setMood('focus');
    });
    input.addEventListener('blur', () => {
      if (scene && !busy) scene.setMood('idle');
    });
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Tab' || event.key === 'CapsLock') return;
      if (event.key.length === 1 || event.key === 'Backspace' || event.key === 'Enter') {
        if (scene) scene.pulse('key');
      }
      if (typeof event.getModifierState === 'function' && els.capsHint) {
        els.capsHint.hidden = !event.getModifierState('CapsLock');
      }
    });
    input.addEventListener('keyup', (event) => {
      if (typeof event.getModifierState === 'function' && els.capsHint) {
        els.capsHint.hidden = !event.getModifierState('CapsLock');
      }
    });
    input.addEventListener('input', () => {
      if (els.error && !els.error.hidden) clearError();
    });
  });
}

/* --------------------------------- 启动 -------------------------------- */

async function boot() {
  bindEvents();
  applyTheme(currentTheme(), false);
  mountScene();

  let data = null;
  try {
    const res = await fetch('/api/auth/status', {
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    });
    if (res.ok) data = await res.json();
  } catch (err) {
    data = null;
  }

  if (data && data.enabled === false) {
    // 鉴权未启用：无需登录，直接进入工作台
    syncConsoleTheme();
    window.location.replace(readNext());
    return;
  }
  if (data && data.authenticated === true && !data.bootstrap) {
    // 已登录（例如手动打开 /login）：直接回工作台
    syncConsoleTheme();
    window.location.replace(readNext());
    return;
  }

  if (data && data.bootstrap) {
    applyMode('setup');
    if (!els.username.value) els.username.value = data.username || 'admin';
  } else {
    applyMode('login');
  }
  if (els.sessionNote && data && data.sessionTtlHours) {
    els.sessionNote.textContent = `会话 ${Math.round(data.sessionTtlHours)}h · HttpOnly Cookie`;
  }

  // 先定模式再揭示表单，避免标题闪动；入场动画由 CSS 过渡完成
  if (els.signin) els.signin.dataset.ready = 'true';

  if (mode === 'setup') {
    (els.password || els.username).focus();
  } else {
    (els.username.value ? els.password : els.username).focus();
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot);
} else {
  boot();
}
