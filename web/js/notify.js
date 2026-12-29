/* ============================================================================
 * notify.js — 浏览器系统级消息气泡（FLAG 捕获提醒）
 * ----------------------------------------------------------------------------
 * 使用 Web Notifications API 在会话解出 FLAG 时弹出系统通知；同时保留页内
 * 提示作为权限未授予 / 非安全上下文时的降级。
 *
 * 去重策略：
 *   1. 按数据库 flag.id 去重（轮询通道）；
 *   2. 按「会话 + flag 值」在 8 秒窗口内去重（SSE 与轮询可能几乎同时到达同一事件）。
 * 首次轮询只建立历史 FLAG 基线，不弹历史通知。
 * ========================================================================== */
(function (global) {
  'use strict';

  var CTFA = (global.CTFA = global.CTFA || {});
  var FLAG_ICON = '/assets/icons/flag.svg';
  var DEDUPE_WINDOW_MS = 8000;
  var seenIds = Object.create(null);
  var lastByKey = Object.create(null);
  var permissionRequested = false;

  function supported() {
    return typeof global.Notification !== 'undefined';
  }

  function requestPermission() {
    if (!supported()) return Promise.resolve('unsupported');
    if (global.Notification.permission === 'granted' || global.Notification.permission === 'denied') {
      return Promise.resolve(global.Notification.permission);
    }
    permissionRequested = true;
    try {
      return Promise.resolve(global.Notification.requestPermission()).catch(function () { return 'denied'; });
    } catch (err) {
      return Promise.resolve('denied');
    }
  }

  /** 首次轮询建立历史基线：这些 FLAG 属于过去捕获，不应弹出通知。 */
  function seed(flagIds) {
    (flagIds || []).forEach(function (id) {
      if (id) seenIds[String(id)] = true;
    });
  }

  function titleOf(conversationId) {
    var list = (CTFA.app && CTFA.app.state && CTFA.app.state.conversations) || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === conversationId) return list[i].title || list[i].id;
    }
    return conversationId || '当前会话';
  }

  function notifyFlag(args) {
    args = args || {};
    var value = String(args.value || '');
    if (!value) return false;
    var id = args.id ? String(args.id) : '';
    var conversationId = String(args.conversationId || '');
    if (id && seenIds[id]) return false;

    var key = conversationId + '|' + value;
    var now = Date.now();
    if (lastByKey[key] && now - lastByKey[key] < DEDUPE_WINDOW_MS) return false;

    if (id) seenIds[id] = true;
    lastByKey[key] = now;

    var title = args.conversationTitle || titleOf(conversationId);
    var body = '会话「' + title + '」已解出 FLAG：' + (value.length > 120 ? value.slice(0, 120) + '…' : value);

    if (supported() && global.Notification.permission === 'granted') {
      try {
        var note = new global.Notification('已解出 FLAG', {
          body: body,
          icon: FLAG_ICON,
          tag: 'excalibur-flag-' + key,
          data: { conversationId: conversationId, flagValue: value }
        });
        note.onclick = function () {
          try { note.close(); } catch (e) { /* ignore */ }
          global.focus();
          if (conversationId) {
            global.dispatchEvent(new global.CustomEvent('ctfa:open-conversation', { detail: { conversationId: conversationId } }));
          }
        };
      } catch (err) { /* 系统通知构造失败时仍保留页内提示 */ }
    } else if (supported() && global.Notification.permission === 'default' && !permissionRequested) {
      requestPermission();
    }

    if (CTFA.timeline && typeof CTFA.timeline.notice === 'function' && !args.silentInPage) {
      CTFA.timeline.notice('🎯 ' + body, 'ok');
    }
    return true;
  }

  CTFA.notify = {
    supported: supported,
    requestPermission: requestPermission,
    seed: seed,
    flag: notifyFlag
  };
})(window);
