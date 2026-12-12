/* Ear Module Center: fixed same-origin endpoints; never replay a write. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory;
  else {
    root.EarModuleCenter = (panel, category, navigate, options) => factory(root, panel, category, navigate, options);
    const recovery = root.document.getElementById('module-center-recovery');
    if (recovery) factory(root, recovery);
  }
})(typeof window !== 'undefined' ? window : globalThis, function boot(win, panel, category, navigate, options) {
  'use strict';
  const {requireAdmin = false} = options ?? {};
  // One template for both embedded categories and the standalone recovery page.
  const shell = win.document.createElement('template');
  shell.innerHTML = `<div class="toolbar">
    <h3>模块列表</h3><button data-module-center="refresh" type="button" disabled>刷新状态</button>
  </div>
  <p data-module-center="status" class="message" role="status">正在读取模块状态…</p>
  <form data-module-center="connect" class="module-center-connect" autocomplete="off" hidden>
    <label>管理员 API 令牌
      <input data-module-center="token" type="password" autocomplete="off" spellcheck="false" size="20">
    </label>
    <button type="submit">连接</button>
  </form>
  <button data-module-center="disconnect" type="button" hidden>断开连接</button>
  <ul data-module-center="modules" class="modules"></ul>
  <template data-module-center="module-template">
    <li class="module">
      <div>
        <p class="category"></p>
        <h3 class="module-title"></h3>
        <p class="description"></p>
        <p class="module-version description" hidden></p>
        <div class="module-view">
          <p class="module-view-status"></p>
          <a class="module-frontend" hidden></a>
        </div>
      </div>
      <div class="controls">
        <div class="module-readout" aria-live="polite">
          <p class="module-install-status" hidden></p>
          <p class="module-status"></p>
          <p class="module-switch-status"></p>
        </div>
        <button class="toggle" type="button" disabled></button>
      </div>
      <p class="module-message message" role="status"></p>
    </li>
  </template>`;
  const controls = [...shell.content.childNodes];
  panel.append(shell.content);
  const lifetime = new AbortController(), events = {signal:lifetime.signal};
  const $ = id => panel.querySelector(`[data-module-center="${id}"]`);
  const standalone = category === undefined;
  const status = $('status');
  const refreshButton = $('refresh');
  const connectForm = $('connect');
  const tokenInput = $('token');
  const disconnectButton = $('disconnect');
  const endpoint = '/v1/module-center';
  const categories = new Map([['collection', '采集渠道'], ['preprocessing', '预处理'], ['application', '应用'], ['client_support', '客户端辅助服务']]);
  const listElement = $('modules');
  const template = $('module-template');
  if (standalone) {
    status.id = 'status'; refreshButton.id = 'refresh'; listElement.id = 'modules';
  }
  const emptyMessage = new Map([['collection', '此部署没有已安装的采集渠道。'],
    ['preprocessing', '此部署没有已安装的预处理模块。'], ['application', '此部署没有已安装的应用。']])
    .get(category) ?? '此部署没有已安装的模块。';
  const rows = new Map();
  const labels = new Map([
    ['manual', '可手动运行'], ['running', '运行中'], ['stopped', '已停止'], ['starting', '正在启动'],
    ['stopping', '正在停止'], ['failed', '失败'], ['unknown', '未知']
  ]);
  let reading = false, readAgain = false, suspended = false, poll = null;
  // The signal also identifies a connection after an await, even if a response is already buffered.
  let connection = new AbortController(), token = null, needsBearer = false;

  function validIdentity(value) {
    return value && typeof value.id === 'string' && /^[a-z][a-z0-9_]{0,54}$/.test(value.id) && categories.has(value.category);
  }

  function validState(value, id) {
    return validIdentity(value) && value.id === id && (value.external === undefined || value.external === false) &&
      (value.manageable === true || value.manageable === undefined) &&
      typeof value.enabled === 'boolean' && Number.isSafeInteger(value.revision) && value.revision >= 1 &&
      labels.has(value.state) && typeof value.pending === 'boolean';
  }

  function label(value, max) {
    return typeof value === 'string' && [...value].length <= max && value.trim() !== '';
  }

  function validEntry(value) {
    if (!validIdentity(value) || !label(value.name, 80) || !label(value.description, 300) ||
        (value.version != null && !label(value.version, 40))) return false;
    const unmanaged = value.manageable === false && value.revision === null && value.pending === false;
    if (value.external === true) {
      return unmanaged && value.installed === true && typeof value.has_view === 'boolean' &&
        (typeof value.enabled === 'boolean' || value.enabled === null) &&
        (value.state === 'running' || value.state === 'unknown');
    }
    if (value.external !== undefined && value.external !== false) return false;
    return value.manageable === false ? unmanaged && value.enabled === null && value.state === 'unknown' :
      validState(value, value.id);
  }

  function createRow(id) {
    const el = template.content.firstElementChild.cloneNode(true);
    const part = (selector) => el.querySelector(selector);
    const row = {el, button: part('.toggle'), controls: part('.controls'), state: part('.module-status'),
      message: part('.module-message'), title: part('.module-title'), category: part('.category'),
      description: part('.description'), version: part('.module-version'), link: part('.module-frontend'),
      installStatus: part('.module-install-status'), switchStatus: part('.module-switch-status'),
      viewStatus: part('.module-view-status'),
      presentation: null, value: null, saving: false, fresh: false, generation: 0, recovery: null};
    const shellId = standalone && [status.id, refreshButton.id, listElement.id].includes(id);
    el.id = standalone && !shellId ? id : `settings-module-${category ?? 'recovery'}-${id}`;
    el.setAttribute('data-module-id', id);
    row.title.id = `${el.id}-title`;
    el.setAttribute('aria-labelledby', row.title.id);
    row.button.setAttribute('aria-describedby', row.title.id);
    row.button.addEventListener('click', () => void toggle(id, row));
    if (navigate) row.link.addEventListener('click', event => {
      if (suspended || rows.get(id) !== row || !row.viewKey || row.link.hidden || event.button !== 0 || event.ctrlKey || event.metaKey ||
          event.shiftKey || event.altKey || event.defaultPrevented) return;
      event.preventDefault(); navigate(row.viewKey, null);
    });
    listElement.append(el);
    rows.set(id, row);
    return row;
  }

  function render(row) {
    const value = row.value;
    const external = value?.external === true;
    const unmanaged = value?.manageable === false;
    const prefix = row.fresh ? '' : '上次读取 · ';
    row.installStatus.hidden = !external;
    row.installStatus.textContent = external ? `${prefix}安装状态：已安装` : '';
    if (external) {
      const access = value.enabled === null ? '未登记或未知' : value.enabled ? '已启用' : '已停用';
      row.switchStatus.textContent = `${prefix}数据访问：${access}`;
      row.state.textContent = `${prefix}运行状态：${value.state === 'running' ? '运行中（据就绪报告）' : '未知（无近期就绪报告）'}`;
    } else {
      const enabledLabel = unmanaged ? '未接入启停管理' : value?.enabled ? '已启用' : '已停用';
      row.state.textContent = value ? `${prefix}运行状态：${labels.get(value.state)}` : '尚未读取';
      row.switchStatus.textContent = value ? `${prefix}启停设置：${enabledLabel}${value.pending ? ' · 等待生效' : ''}` : '';
    }
    row.button.textContent = row.saving ? '正在提交…' : !value ? '切换启用状态' : value.enabled ? '停用' : '启用';
    row.button.disabled = suspended || !row.fresh || row.saving || !value || unmanaged || value.pending;
    if (!value || unmanaged) row.button.remove();
    else if (!row.button.parentNode) row.controls.append(row.button);
    const presentation = row.presentation;
    if (presentation) {
      row.title.textContent = presentation.name;
      row.category.textContent = categories.get(presentation.category);
      row.description.textContent = presentation.description;
      row.version.hidden = !presentation.version;
      row.version.textContent = presentation.version ? `版本：${presentation.version}` : '';
    }
    const frontend = presentation?.frontend;
    const hasView = external ? value.has_view : Boolean(frontend);
    const hasLabel = hasView && label(frontend?.label, 40);
    // Assets are only an advertisement here: this controller never loads them.
    row.viewKey = (!standalone || external) && hasLabel && typeof frontend.view_id === 'string' &&
      /^[a-z][a-z0-9-]{0,54}$/.test(frontend.view_id) && Array.isArray(frontend.assets) && frontend.assets.length > 0
      ? frontend.view_id : null;
    const safePath = hasLabel && typeof frontend.path === 'string' && /^\/[a-z][a-z0-9-]{0,54}\/$/.test(frontend.path)
      ? frontend.path : null;
    const href = row.viewKey ? `/results/?view=module&item=${row.viewKey}` : safePath;
    // A hosted view can still show existing results when admission is disabled.
    const canOpenView = href && row.fresh && !suspended && (value?.enabled || unmanaged || row.viewKey);
    row.viewStatus.textContent = !hasView ? '网页视图：未提供' : !href ? '网页视图：无可用入口' :
      !row.fresh || suspended ? '网页视图：状态待刷新' :
        canOpenView ? '网页视图：可打开' : '网页视图：当前不可打开';
    if (canOpenView) {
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
    if (token !== null) headers.Authorization = `Bearer ${token}`;
    const options = { method: 'GET', headers, mode: 'same-origin', redirect: 'error',
      credentials: 'omit', cache: 'no-store', referrerPolicy: 'no-referrer',
      signal: AbortSignal.any([connection.signal, AbortSignal.timeout(15000)]) };
    if (body) {
      options.method = 'PUT';
      headers['Content-Type'] = 'application/json';
      options.body = JSON.stringify(body);
    }
    return win.fetch(path, options);
  }

  function readError(code) {
    if (code === 403) return '没有查看模块的权限，或服务拒绝了此连接。';
    if (code === 404) return '此部署未开放模块中心。';
    return '无法读取模块状态，请刷新状态后再操作。';
  }

  function cancelPoll() {
    if (poll !== null) win.clearTimeout(poll);
    poll = null;
  }

  function paintConnection() {
    connectForm.hidden = suspended || !needsBearer || token !== null;
    disconnectButton.hidden = suspended || token === null;
    refreshButton.disabled = suspended || reading || (needsBearer && token === null);
  }

  function resetConnection(clearRows) {
    connection.abort();
    connection = new AbortController();
    token = null;
    tokenInput.value = '';
    reading = readAgain = false;
    cancelPoll();
    if (clearRows) {
      rows.clear();
      listElement.replaceChildren();
    } else for (const row of rows.values()) {
      if (row.saving) {
        row.recovery = '变更结果无法确认；不会自动重试。';
        row.message.textContent = `${row.recovery} 请先刷新状态。`;
      }
      row.saving = row.fresh = false;
      render(row);
    }
  }

  function requireBearer(message) {
    resetConnection(true);
    needsBearer = true;
    paintConnection();
    status.textContent = message;
  }

  function handleAuthFailure(code) {
    if (code === 401) {
      requireBearer(token === null ? '请使用管理员 API 令牌连接。' : '令牌无效或已撤销，请重新输入管理员 API 令牌。');
    } else if (code === 403 && token !== null) {
      requireBearer('没有当前管理员权限，请更换管理员 API 令牌。');
    } else return false;
    return true;
  }

  function schedulePoll() {
    if (!suspended && !reading && poll === null && [...rows.values()].some(row => row.fresh && row.value?.pending)) {
      poll = win.setTimeout(() => { poll = null; void refresh(true); }, 2000);
    }
  }

  async function refresh(quiet = false) {
    if (suspended || (needsBearer && token === null)) return;
    if (reading) { readAgain = true; return; }
    const active = connection.signal;
    reading = true;
    cancelPoll();
    paintConnection();
    if (!quiet) status.textContent = '正在读取模块状态…';
    // Don't let an older list response overwrite a row changed by an overlapping PUT.
    const snapshots = [...rows].filter(([, row]) => !row.saving).map(([id, row]) => [id, row.generation]);
    const canApply = (id, generation) => rows.get(id).generation === generation && !rows.get(id).saving;
    let code, ok = false, empty = false;
    try {
      const response = await request(endpoint);
      if (active.aborted) return;
      code = response.status;
      if (handleAuthFailure(code)) return;
      if (response.ok) {
        const data = await response.json();
        if (active.aborted) return;
        const modules = data?.modules;
        if (!Array.isArray(modules) || !modules.every(validEntry) ||
            new Set(modules.map(value => value.id)).size !== modules.length) throw Error();
        const list = standalone ? modules : modules.filter(value => value.category === category);
        const values = new Map(list.map(value => [value.id, value]));
        empty = list.length === 0;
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
    if (active.aborted) return;
    if (!ok) for (const [id, generation] of snapshots) {
      if (!canApply(id, generation)) continue;
      const row = rows.get(id);
      row.fresh = false;
      render(row);
    }
    status.textContent = ok ? (empty ? emptyMessage : '已读取模块状态。') : readError(code);
    reading = false;
    paintConnection();
    if (readAgain) {
      readAgain = false;
      void refresh();
    } else schedulePoll();
  }

  async function toggle(id, row) {
    if (suspended || rows.get(id) !== row || row.button.disabled || row.value?.manageable === false) return;
    const active = connection.signal;
    const { enabled, revision } = row.value;
    row.saving = true;
    row.generation++;
    row.message.textContent = '正在提交变更…';
    render(row);
    let reconcile = false;
    try {
      const response = await request(`${endpoint}/${id}`, { enabled: !enabled, expected_revision: revision });
      if (active.aborted || handleAuthFailure(response.status)) return;
      if (response.status === 409) {
        row.recovery = '模块设置已变化，本次未提交。';
        reconcile = true;
      } else if (response.status === 403 || response.status === 404) {
        row.recovery = response.status === 403 ? '操作未获允许，请检查当前权限。' : readError(response.status);
      } else {
        if (!response.ok) throw Error();
        const value = await response.json();
        if (active.aborted) return;
        if (!validState(value, id) || value.category !== row.presentation.category || value.revision <= revision || value.enabled === enabled) throw Error();
        row.value = value;
        row.message.textContent = value.pending ? '已提交，等待生效。' : '已更新启用设置。';
      }
    } catch (_) {
      if (active.aborted) return;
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

  connectForm.addEventListener('submit', event => {
    event.preventDefault();
    if (connectForm.hidden) return;
    const candidate = tokenInput.value;
    tokenInput.value = '';
    if (candidate.length !== 43 || !/^[A-Za-z0-9_-]+$/.test(candidate)) {
      status.textContent = '请输入 43 位管理员 API 令牌。';
      return;
    }
    token = candidate;
    void refresh();
  }, events);
  disconnectButton.addEventListener('click', () => {
    if (!disconnectButton.hidden) requireBearer('已断开连接，令牌已清除。');
  }, events);
  refreshButton.addEventListener('click', () => void refresh(), events);
  let resumeOnRestore = false;
  function hide() {
    suspended = true;
    resetConnection(token !== null);
    paintConnection();
  }
  function show() {
    if (!suspended) return;
    suspended = false;
    start();
  }
  function start() {
    if (requireAdmin) requireBearer('请使用管理员 API 令牌连接。');
    else { needsBearer = false; void refresh(); }
  }
  win.addEventListener('pagehide', () => { resumeOnRestore = !suspended; hide(); }, events);
  win.addEventListener('pageshow', event => {
    if (event.persisted && resumeOnRestore && suspended) show();
  }, events);
  start();
  return {show, hide, destroy() {
    lifetime.abort();
    suspended = true;
    resetConnection(true);
    for (const node of controls) node.remove();
  }};
});
