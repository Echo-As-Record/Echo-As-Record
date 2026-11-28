/* Ear Module Center: fixed same-origin endpoints; never replay a write. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory;
  else {
    root.EarModuleCenter = (panel, navigate) => factory(root, panel, navigate);
    if (root.document.getElementById('module-template')) factory(root);
  }
})(typeof window !== 'undefined' ? window : globalThis, function boot(win, panel, navigate) {
  'use strict';
  const $ = id => panel ? panel.querySelector(`[data-module-center="${id}"]`) : win.document.getElementById(id);
  const status = $('status');
  const refreshButton = $('refresh');
  const endpoint = '/v1/module-center';
  const categories = new Map([['preprocessing', '预处理'], ['application', '应用']]);
  const bundled = new Map([['location_upload','location'], ['recording_upload','recording']]);
  const standalone = new Map([['results','/results/'], ['recording_upload','/recording-upload/']]);
  const listElement = $('modules');
  const template = $('module-template');
  const rows = new Map();
  const labels = new Map([
    ['manual', '可手动运行'], ['running', '运行中'], ['stopped', '已停止'], ['starting', '正在启动'],
    ['stopping', '正在停止'], ['failed', '失败'], ['unknown', '未知']
  ]);
  let reading = false, readAgain = false, suspended = false, poll = null;

  function validState(value, id) {
    return value && typeof id === 'string' && /^[a-z][a-z0-9_]{0,54}$/.test(id) && value.id === id &&
      categories.has(value.category) && typeof value.enabled === 'boolean' &&
      Number.isSafeInteger(value.revision) && value.revision >= 1 &&
      labels.has(value.state) && typeof value.pending === 'boolean';
  }

  function label(value, max) {
    return typeof value === 'string' && value.length <= max && value.trim() !== '';
  }

  function validEntry(value) {
    return validState(value, value?.id) && label(value.name, 80) && label(value.description, 300) &&
      (value.version === null || label(value.version, 40)) &&
      (value.frontend === null || (value.frontend && label(value.frontend.label, 40) &&
        (value.frontend.path == null || (typeof value.frontend.path === 'string' && /^\/[a-z][a-z0-9-]{0,54}\/$/.test(value.frontend.path))) &&
        (value.frontend.view_id == null || label(value.frontend.view_id, 55))));
  }

  function createRow(id) {
    const el = template.content.firstElementChild.cloneNode(true);
    const part = (selector) => el.querySelector(selector);
    const row = {el, button: part('.toggle'), state: part('.module-status'),
      message: part('.module-message'), title: part('.module-title'), category: part('.category'),
      description: part('.description'), link: part('.module-frontend'),
      presentation: null, value: null, saving: false, fresh: false, generation: 0, recovery: null};
    el.id = panel ? `settings-module-${id}` : id;
    if (panel) el.setAttribute('data-module-id', id);
    row.title.id = `${el.id}-title`;
    el.setAttribute('aria-labelledby', row.title.id);
    row.button.setAttribute('aria-describedby', row.title.id);
    row.button.addEventListener('click', () => void toggle(id, row));
    if (navigate) row.link.addEventListener('click', event => {
      if (!row.viewKey || row.link.hidden || event.button !== 0 || event.ctrlKey || event.metaKey ||
          event.shiftKey || event.altKey || event.defaultPrevented) return;
      event.preventDefault(); navigate(row.viewKey,null);
    });
    listElement.append(el);
    rows.set(id, row);
    return row;
  }

  function render(row) {
    const value = row.value;
    row.state.textContent = value ? `${row.fresh ? '' : '上次读取：'}${value.enabled ? '已启用' : '已停用'}` +
      ` · 运行状态：${labels.get(value.state)}${value.pending ? ' · 等待生效' : ''}` : '尚未读取';
    row.button.textContent = row.saving ? '正在提交…' : !value ? '切换启用状态' : value.enabled ? '停用' : '启用';
    row.button.disabled = suspended || !row.fresh || row.saving || !value || value.pending;
    const presentation = row.presentation;
    if (presentation) {
      row.title.textContent = presentation.name;
      row.category.textContent = categories.get(presentation.category);
      row.description.textContent = presentation.description;
    }
    const frontend = presentation?.frontend;
    const local = bundled.get(presentation?.id);
    const knownBundle = local !== undefined && frontend?.view_id === local;
    const fixed = standalone.get(presentation?.id);
    row.viewKey = knownBundle && panel ? local : null;
    // Registry data may identify a packaged view, but never supplies a target URL.
    // The old fixed link is still available to the standalone recovery page.
    const href = row.viewKey ? `/results/?view=module&item=${row.viewKey}` :
      fixed && frontend?.path === fixed && (frontend.view_id == null || knownBundle) ? fixed : null;
    if (href && row.fresh && (value?.enabled || row.viewKey)) {
      row.link.textContent = frontend.label;
      row.link.setAttribute('href', href);
      row.link.hidden = false;
    } else {
      row.link.hidden = true;
      row.link.removeAttribute('href');
    }
  }

  function request(path, body) {
    const headers = { Accept: 'application/json' };
    const options = { method: 'GET', headers, mode: 'same-origin', redirect: 'error',
      credentials: 'omit', cache: 'no-store', referrerPolicy: 'no-referrer', signal: AbortSignal.timeout(15000) };
    if (body) {
      options.method = 'PUT';
      headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }
    return win.fetch(path, options);
  }

  function readError(code) {
    if (code === 401) return '此实例需要 API 令牌；模块中心页面当前仅支持回环免登录。';
    if (code === 403) return '没有查看模块的权限，或服务拒绝了此连接。';
    if (code === 404) return '此部署未开放模块中心。';
    return '无法读取模块状态，请刷新状态后再操作。';
  }

  function cancelPoll() {
    if (poll !== null) win.clearTimeout(poll);
    poll = null;
  }

  function schedulePoll() {
    if (!suspended && !reading && poll === null && [...rows.values()].some(row => row.fresh && row.value?.pending)) {
      poll = win.setTimeout(() => { poll = null; void refresh(true); }, 2000);
    }
  }

  async function refresh(quiet = false) {
    if (suspended) return;
    if (reading) { readAgain = true; return; }
    reading = true;
    cancelPoll();
    refreshButton.disabled = true;
    if (!quiet) status.textContent = '正在读取模块状态…';
    // Don't let an older list response overwrite a row changed by an overlapping PUT.
    const snapshots = [...rows].filter(([, row]) => !row.saving).map(([id, row]) => [id, row.generation]);
    const canApply = (id, generation) => rows.get(id).generation === generation && !rows.get(id).saving;
    let code, ok = false;
    try {
      const response = await request(endpoint);
      code = response.status;
      if (response.ok) {
        const data = await response.json();
        const list = data?.modules;
        if (!Array.isArray(list) || !list.length || list.length > 32 || !list.every(validEntry)) throw Error();
        const values = new Map(list.map(value => [value.id, value]));
        if (values.size !== list.length) throw Error();
        const targets = new Map(snapshots);
        for (const entry of list) {
          if (!rows.has(entry.id)) targets.set(entry.id, createRow(entry.id).generation);
        }
        for (const [id, generation] of targets) {
          if (!canApply(id, generation)) continue;
          const row = rows.get(id);
          row.value = values.get(id) ?? null;
          row.presentation = row.value;
          row.fresh = row.value !== null;
          row.el.hidden = !row.fresh;
          if (!row.value) {
            row.recovery = null;
            row.message.textContent = '';
          } else if (row.recovery) {
            row.message.textContent = `${row.recovery} 已刷新状态，请核对后再决定是否操作。`;
            row.recovery = null;
          } else if (!row.value.pending && row.message.textContent === '已提交，等待生效。') {
            row.message.textContent = '';
          }
          render(row);
        }
        ok = true;
      }
    } catch (_) { /* Do not display server payloads or internal exceptions. */ }
    if (!ok) for (const [id, generation] of snapshots) {
      if (!canApply(id, generation)) continue;
      const row = rows.get(id);
      row.fresh = false;
      render(row);
    }
    status.textContent = ok ? '已读取模块状态。' : readError(code);
    reading = false;
    refreshButton.disabled = false;
    if (readAgain) {
      readAgain = false;
      void refresh();
    } else schedulePoll();
  }

  async function toggle(id, row) {
    if (row.button.disabled) return;
    const { enabled, revision } = row.value;
    row.saving = true;
    row.generation++;
    row.message.textContent = '正在提交变更…';
    render(row);
    let reconcile = false;
    try {
      const response = await request(`${endpoint}/${id}`, { enabled: !enabled, expected_revision: revision });
      if (response.status === 409) {
        row.recovery = '模块设置已变化，本次未提交。';
        reconcile = true;
      } else if (response.status === 401 || response.status === 403 || response.status === 404) {
        row.recovery = response.status === 403 ? '操作未获允许，请检查当前权限。' : readError(response.status);
      } else {
        if (!response.ok) throw Error();
        const value = await response.json();
        if (!validState(value, id) || value.category !== row.presentation.category || value.revision <= revision || value.enabled === enabled) throw Error();
        row.value = value;
        row.message.textContent = value.pending ? '已提交，等待生效。' : '已更新启用设置。';
      }
    } catch (_) {
      row.recovery = '变更结果无法确认；不会自动重试。';
    }
    if (row.recovery) {
      row.fresh = false;
      row.message.textContent = reconcile ? `${row.recovery} 正在刷新状态…` : `${row.recovery} 请先刷新状态。`;
    }
    row.saving = false;
    render(row);
    if (reconcile) void refresh();
    else schedulePoll();
  }

  refreshButton.addEventListener('click', () => void refresh());
  let resumeOnRestore = false;
  function hide() {
    suspended = true;
    cancelPoll();
    for (const row of rows.values()) render(row);
  }
  function show() {
    suspended = false;
    for (const row of rows.values()) { row.fresh = false; render(row); }
    void refresh();
  }
  win.addEventListener('pagehide', () => { resumeOnRestore = !suspended; hide(); });
  win.addEventListener('pageshow', event => {
    if (event.persisted && resumeOnRestore && suspended) show();
  });
  void refresh();
  return {show, hide};
});
