/* ============================================================================
 * kb.js — 知识库管理视图（P2 前端）
 * ----------------------------------------------------------------------------
 * - 顶栏「知识库」视图：文档列表（标题/分类/标签/来源/大小/命中）+ 导入 / 粘贴导入 / 检索 / 删除；
 * - 导入 .md 文件（可多选），SHA256 去重（重复导入提示已有文档）；
 * - 检索走 /api/kb/search（与 Agent 的 kb_search 同一链路，返回摘要卡）；
 * - 原文查看走 /api/kb/{id}/raw（人工查看不脱敏；Agent 侧 kb_read 始终抹除 flag）；
 * - 所有删除走二次确认弹窗。
 * 对外：CTFA.kb.*
 * ========================================================================== */
(function (global) {
  'use strict';

  var CTFA = (global.CTFA = global.CTFA || {});
  var doc = global.document;

  var state = {
    docs: [],
    loaded: false,
    searching: false   // true = 当前展示的是检索结果（而非全量列表）
  };

  var refs = {};

  function el(tag, cls, text) {
    var node = doc.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function notice(text, tone) {
    if (CTFA.timeline && typeof CTFA.timeline.notice === 'function') {
      CTFA.timeline.notice(text, tone || 'info');
    }
  }

  function confirm(options) {
    if (CTFA.conversations && CTFA.conversations.confirmDialog) {
      return CTFA.conversations.confirmDialog(options);
    }
    return Promise.resolve(global.confirm((options && options.title) || '请确认'));
  }

  function api() { return CTFA.api.request.apply(CTFA.api, arguments); }

  function humanSize(bytes) {
    return CTFA.attachments ? CTFA.attachments.humanSize(bytes) : String(bytes || 0) + 'B';
  }

  function currentCategory() {
    return (refs.categoryFilter && refs.categoryFilter.value) || '';
  }

  /* ------------------------------ 数据加载 ------------------------------ */

  function load() {
    return api('/api/kb' + (currentCategory() ? '?category=' + encodeURIComponent(currentCategory()) : ''))
      .then(function (data) {
        state.docs = (data && data.docs) || [];
        state.loaded = true;
        state.searching = false;
        renderList();
        renderSummary(state.docs.length + ' 篇文档（' + ((data && data.categories) || []).join(' / ') + '）');
        return state.docs;
      }).catch(function (err) {
        notice('加载知识库失败：' + err.message, 'error');
        return [];
      });
  }

  function search(q) {
    var term = String(q || '').trim();
    if (!term) return load();
    return api('/api/kb/search?q=' + encodeURIComponent(term)
      + (currentCategory() ? '&category=' + encodeURIComponent(currentCategory()) : ''))
      .then(function (data) {
        state.docs = (data && data.docs) || [];
        state.searching = true;
        renderList();
        renderSummary('检索「' + term + '」命中 ' + state.docs.length + ' 篇（清空关键词回车恢复全量列表）');
        return state.docs;
      }).catch(function (err) {
        notice('检索失败：' + err.message, 'error');
        return [];
      });
  }

  /* ------------------------------- 渲染 ------------------------------- */

  function renderSummary(text) {
    if (refs.summary) refs.summary.textContent = text;
  }

  function renderList() {
    var box = refs.list;
    if (!box) return;
    box.textContent = '';
    if (!state.docs.length) {
      box.appendChild(el('li', 'admin-empty', state.searching
        ? '没有命中的文档。换个关键词试试（技术名、漏洞名、分类均可）。'
        : '知识库还是空的。导入优质 .md writeup，或把会话 WP 栏目里的成果一键沉淀进来。'));
      return;
    }
    state.docs.forEach(function (doc_) { box.appendChild(docCard(doc_)); });
  }

  function docCard(doc) {
    var li = el('li', 'list-item kb-doc');
    var main = el('div', 'li-main');
    var head = el('div', 'kb-doc-head');
    head.appendChild(el('span', 'li-title', doc.title || doc.id));
    head.appendChild(el('span', 'chip', doc.category || 'misc'));
    if (state.searching) head.appendChild(el('span', 'chip kb-hit', '命中'));
    main.appendChild(head);
    if (doc.summary) main.appendChild(el('span', 'li-sub kb-summary', doc.summary));
    var tags = Array.isArray(doc.tags) ? doc.tags : [];
    var meta = (doc.sourceType === 'session_wp' ? '来源 会话WP' : '来源 外部导入')
      + ' · ' + humanSize(doc.chars || 0) + ' 字符'
      + (doc.hits ? ' · 被检索 ' + doc.hits + ' 次' : '')
      + ' · ' + (doc.updatedAt || doc.createdAt || '');
    main.appendChild(el('span', 'li-sub mono', meta));
    if (tags.length) {
      var tagRow = el('div', 'kb-tags');
      tags.forEach(function (t) { tagRow.appendChild(el('span', 'chip kb-tag', t)); });
      main.appendChild(tagRow);
    }
    li.appendChild(main);

    var actions = el('div', 'admin-actions');
    var raw = el('button', 'mini-btn', '原文');
    raw.type = 'button';
    raw.title = '查看原始 markdown（人工查看不脱敏；Agent 检索时 flag 自动抹除）';
    raw.addEventListener('click', function () {
      global.open('/api/kb/' + encodeURIComponent(doc.id) + '/raw', '_blank', 'noopener');
    });
    var del = el('button', 'mini-btn danger', '删除');
    del.type = 'button';
    del.addEventListener('click', function () { remove(doc); });
    actions.appendChild(raw);
    actions.appendChild(del);
    li.appendChild(actions);
    return li;
  }

  /* ------------------------------- 动作 ------------------------------- */

  function pickFiles() {
    if (refs.fileInput) refs.fileInput.click();
  }

  function importFiles(files) {
    var list = Array.prototype.slice.call(files || []);
    if (!list.length) return Promise.resolve(false);
    var done = 0, dup = 0, failed = 0;
    var seq = list.reduce(function (p, file) {
      return p.then(function () {
        return readFile(file).then(function (content) {
          return api('/api/kb/import', {
            method: 'POST',
            body: { content: content, filename: file.name, title: '' }
          }).then(function (resp) {
            if (resp && resp.duplicate) dup++;
            else done++;
          }).catch(function () { failed++; });
        });
      });
    }, Promise.resolve());
    return seq.then(function () {
      var parts = [];
      if (done) parts.push('导入 ' + done + ' 篇');
      if (dup) parts.push(dup + ' 篇已存在（SHA 去重跳过）');
      if (failed) parts.push(failed + ' 篇失败');
      notice(parts.length ? parts.join('，') : '未导入任何文件', failed && !done ? 'error' : 'ok');
      return load();
    });
  }

  function readFile(file) {
    return new Promise(function (resolve, reject) {
      var reader = new global.FileReader();
      reader.onload = function () { resolve(String(reader.result || '')); };
      reader.onerror = function () { reject(new Error('读取文件失败：' + file.name)); };
      reader.readAsText(file, 'utf-8');
    });
  }

  function openPaste() {
    if (!refs.pasteBox) return;
    refs.pasteBox.hidden = false;
    if (refs.pasteTitle) refs.pasteTitle.focus();
  }

  function closePaste() {
    if (!refs.pasteBox) return;
    refs.pasteBox.hidden = true;
    if (refs.pasteTitle) refs.pasteTitle.value = '';
    if (refs.pasteText) refs.pasteText.value = '';
  }

  function submitPaste() {
    var content = refs.pasteText ? refs.pasteText.value.trim() : '';
    if (!content) { notice('请先粘贴 Markdown 正文', 'warn'); return Promise.resolve(false); }
    return api('/api/kb/import', {
      method: 'POST',
      body: {
        content: content,
        filename: 'paste.md',
        title: refs.pasteTitle ? refs.pasteTitle.value.trim() : ''
      }
    }).then(function (resp) {
      if (resp && resp.duplicate) notice('内容已存在（SHA256 相同），未重复导入', 'warn');
      else notice('已导入：' + ((resp && resp.doc && resp.doc.title) || '未命名'), 'ok');
      closePaste();
      return load();
    }).catch(function (err) {
      notice('导入失败：' + err.message, 'error');
      return false;
    });
  }

  function remove(doc) {
    return confirm({
      title: '删除知识库文档「' + (doc.title || doc.id) + '」',
      lines: ['将永久删除该文档及其正文文件，此操作不可恢复。'],
      confirmText: '删除'
    }).then(function (okay) {
      if (!okay) return false;
      return api('/api/kb/' + encodeURIComponent(doc.id), { method: 'DELETE' })
        .then(function () {
          notice('已删除：' + (doc.title || doc.id), 'ok');
          return load();
        }).catch(function (err) {
          notice('删除失败：' + err.message, 'error');
          return false;
        });
    });
  }

  /* ------------------------------ 初始化 ------------------------------ */

  function init() {
    refs.list = doc.getElementById('kb-doc-list');
    refs.summary = doc.getElementById('kb-summary');
    refs.searchInput = doc.getElementById('kb-search-input');
    refs.categoryFilter = doc.getElementById('kb-category-filter');
    refs.fileInput = doc.getElementById('kb-file-input');
    refs.pasteBox = doc.getElementById('kb-paste-box');
    refs.pasteTitle = doc.getElementById('kb-paste-title');
    refs.pasteText = doc.getElementById('kb-paste-text');

    bind('btn-kb-import', pickFiles);
    bind('btn-kb-paste', openPaste);
    bind('btn-kb-refresh', function () {
      if (refs.searchInput) refs.searchInput.value = '';
      return load();
    });
    bind('btn-kb-search', function () { return search(refs.searchInput && refs.searchInput.value); });
    bind('btn-kb-paste-submit', submitPaste);
    bind('btn-kb-paste-cancel', closePaste);

    if (refs.fileInput) {
      refs.fileInput.addEventListener('change', function () {
        var files = refs.fileInput.files;
        importFiles(files);
        refs.fileInput.value = '';   // 允许重复选择同一文件
      });
    }
    if (refs.searchInput) {
      refs.searchInput.addEventListener('keydown', function (evt) {
        if (evt.key === 'Enter') {
          evt.preventDefault();
          search(refs.searchInput.value);
        }
      });
    }
    if (refs.categoryFilter) {
      refs.categoryFilter.addEventListener('change', function () {
        var q = refs.searchInput ? refs.searchInput.value.trim() : '';
        if (q) return search(q);
        return load();
      });
    }
    return load();
  }

  function bind(id, handler) {
    var node = doc.getElementById(id);
    if (node) node.addEventListener('click', function () { handler(); });
  }

  CTFA.kb = {
    init: init,
    load: load,
    search: search,
    importFiles: importFiles,
    renderList: renderList,
    state: state
  };
})(window);
