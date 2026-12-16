'use strict';
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = (...args) => factory(require('./module-ui.js'), ...args);
  else root.EarResultsSettings = (...args) => factory(root.EarModuleUI, ...args);
})(typeof window !== 'undefined' ? window : globalThis, function (ui, win, navigate, navigateBundle, localControllers = {}, getAccountToken = () => null, managedAccess = {}) {
  const doc = win.document;
  const $ = id => doc.getElementById(id);
  const nav = $('results-settings-nav');
  const progress = $('results-settings-nav-status');
  const panels = new Map([...doc.querySelectorAll('#results-settings-content [data-setting-id]')]
    .map(panel => [panel.dataset.settingId, panel]));
  const categories = new Map([
    ['collection-modules', 'collection'], ['preprocessing-modules', 'preprocessing'],
    ['application-modules', 'application'], ['client-support', 'client_support']
  ]);
  const accountModelPanel = $('results-account-model');
  const mounts = new Map();
  if (typeof win.EarModelSettings === 'function' || accountModelPanel) {
    mounts.set('model-gateway', panel => accountModel
      ? mountAccountModel(getAccountToken)
      : win.EarModelSettings(panel, {requireAdmin:formal}));
  }
  for (const [id, category] of categories) {
    mounts.set(id, panel => accountModules
      ? mountModuleControls(panel, {category, getToken:getAccountToken})
      : win.EarModuleCenter(panel, category, navigateBundle, {requireAdmin:formal}));
  }
  const links = new Map(), controllers = new Map(), sections = new Set(), dynamicPanels = new Set();
  const personalNav = $('personal-settings-nav'), moduleNav = $('user-modules-setting-nav');
  const operatorNav = $('operator-settings-nav'), globalId = 'global-module-controls';
  const systemPrefix = 'system-parameters-';
  const systemLinks = new Map(), systemNav = $('system-parameters-nav'), systemStatus = $('system-parameters-status');
  const directoryTask = task(); let directoryLoaded = false;
  const accountsId = 'managed-accounts', systemModelId = 'system-model', modelPolicyId = 'model-policy';
  const localLinks = new Map([
    ['account', $('account-settings-link')], ['user-modules', $('user-modules-link')],
    [globalId, $('global-module-controls-link')], [accountsId, $('managed-accounts-link')],
    [systemModelId, $('system-model-link')], [modelPolicyId, $('model-policy-link')],
    ['device-exchange', $('device-exchange-link')], ['my-devices', $('my-devices-link')]
  ].filter(([, anchor]) => anchor));
  const localVisible = new Set();
  personalNav?.remove(); operatorNav?.remove();
  for (const [id, anchor] of localLinks) {
    anchor.addEventListener('click', event => {
      if (!localVisible.has(id) || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault(); navigate(id);
    });
  }
  mounts.set(accountsId, mountManagedAccounts);
  mounts.set('my-devices', mountMyDevices);
  mounts.set('device-exchange', mountDeviceExchange);
  mounts.set(systemModelId, mountSystemModel);
  mounts.set(modelPolicyId, mountModelPolicy);
  mounts.set(globalId, () => mountModuleControls($('global-module-content'), managedMode
    ? {system:true, getToken:managedAccess.getToken}
    : {adminForm:$('global-module-connect'), disconnect:$('global-module-disconnect'), adminInput:$('global-module-token')}));
  let mountModule, formal = false, managedMode = false, accountModules = false, accountModel = false;
  let loaded = false, pending, active = false, selected = null, search = '', current = null, coreDefault;

  function deactivate() {
    (localControllers[current] ?? controllers.get(current))?.hide?.();
    current = null;
  }
  function itemHref(id) {
    const q = new URLSearchParams(search);
    q.set('view', 'settings'); q.set('item', id);
    return '/results/?' + q.toString();
  }
  function addCollectionPanel(item) {
    const panel = doc.createElement('article');
    panel.id = 'results-collection-modules'; panel.className = 'embedded-module-center';
    panel.hidden = true; panel.dataset.settingId = item.id;
    const heading = doc.createElement('h2'); heading.textContent = item.label;
    heading.id = 'results-collection-modules-heading';
    panel.setAttribute('aria-labelledby', heading.id);
    const help = doc.createElement('p'); help.className = 'subtle';
    help.dataset.legacyModuleHelp = '';
    help.textContent = '启用或停用已接入管理的采集渠道，不会自动导入历史记录。';
    panel.append(heading, help);
    $('results-settings-content').append(panel);
    panels.set(item.id, panel); dynamicPanels.add(item.id);
    return true;
  }
  function hasMount(id) {
    if (id === 'model-gateway') return accountModel ? !!accountModelPanel : !managedMode && typeof win.EarModelSettings === 'function';
    if (categories.has(id)) return accountModules || (!managedMode && typeof win.EarModuleCenter === 'function');
    return mounts.has(id);
  }
  function addModulePanel(groupId, item) {
    if (groupId === 'core' && item.id === 'collection-modules' && hasMount(item.id)) {
      return addCollectionPanel(item);
    }
    if (groupId !== 'preprocessing-settings' && groupId !== 'application-settings') return false;
    const modules = win.EarResultsModules;
    const view = modules?.settingsView?.(item);
    if (!view || typeof modules.settingsHost !== 'function') return false;
    const panel = doc.createElement('article');
    panel.className = 'settings-panel'; panel.hidden = true; panel.dataset.settingId = view.key;
    const heading = doc.createElement('h2'); heading.textContent = view.label;
    heading.id = `results-${view.key}-heading`;
    panel.setAttribute('aria-labelledby', heading.id);
    const slot = doc.createElement('div'); panel.append(heading, slot);
    $('results-settings-content').append(panel);
    panels.set(view.key, panel); dynamicPanels.add(view.key);
    mounts.set(view.key, () => (mountModule ??= modules.settingsHost(win)).mount(view, slot));
    return true;
  }
  function paint() {
    if (!active) return;
    const id = localVisible.has(selected) || links.has(selected) ? selected
      : localVisible.values().next().value ?? coreDefault ?? links.keys().next().value;
    for (const [key, anchor] of localLinks) {
      if (id === key && localVisible.has(key)) anchor.setAttribute('aria-current', 'page');
      else anchor.removeAttribute('aria-current');
    }
    for (const [key, link] of links) {
      link.href = itemHref(key);
      if (key === id) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    for (const [key, panel] of panels) panel.hidden = key !== id || (key === 'model-gateway' && accountModel);
    if (accountModelPanel) accountModelPanel.hidden = id !== 'model-gateway' || !accountModel;
    $('results-settings-empty').hidden = !loaded || id !== undefined;
    if (id === current) return;
    deactivate();
    current = id;
    if (id === undefined) return;
    if (localControllers[id]) localControllers[id].show();
    else if (controllers.has(id)) controllers.get(id).show?.();
    else controllers.set(id, mounts.get(id)(panels.get(id)));
  }
  async function load(token) {
    // Public navigation is unchanged outside the formal account gate.
    if (loaded || pending || (formal && !token)) return;
    const controller = pending = new AbortController();
    progress.hidden = false; progress.textContent = '正在读取可用设置…';
    try {
      const res = await win.fetch('/v1/settings/navigation', {
        method: 'GET', mode: 'same-origin', redirect: 'error', credentials: 'omit',
        cache: 'no-store', referrerPolicy: 'no-referrer',
        headers: formal ? {Accept:'application/json', Authorization:`Bearer ${token}`} : {Accept:'application/json'},
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)])
      });
      if (pending !== controller) return;
      if (!res.ok) throw Error();
      const {groups} = await res.json();
      if (pending !== controller) return;
      if (!Array.isArray(groups) || groups.length > 8) throw Error();
      for (const group of groups) {
        if (!group || typeof group.label !== 'string' || !Array.isArray(group.items) || group.items.length > 32) continue;
        const section = doc.createElement('section');
        if (group.id === 'core') section.dataset.settingsGroup = 'core';
        const heading = doc.createElement('h3'); heading.textContent = group.label;
        const list = doc.createElement('ul');
        for (const item of group.items) {
          if (!item || links.has(item.id) || localLinks.has(item.id) || typeof item.label !== 'string' || !item.label.trim()) continue;
          if (panels.has(item.id) ? !hasMount(item.id) : !addModulePanel(group.id, item)) continue;
          if (group.id === 'core') coreDefault ??= item.id;
          const cell = doc.createElement('li');
          const a = doc.createElement('a'); a.className = 'day';
          a.textContent = item.id === 'model-gateway' && accountModel ? '个人模型网关' : item.label;
          a.href = itemHref(item.id);
          a.addEventListener('click', event => {
            if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            event.preventDefault(); navigate(item.id);
          });
          links.set(item.id, a); cell.append(a); list.append(cell);
        }
        if (list.childElementCount) {
          section.append(heading, list);
          if (operatorNav?.parentNode === nav) nav.insertBefore(section, operatorNav);
          else nav.append(section);
          sections.add(section);
        }
      }
      loaded = true; progress.hidden = true; paint();
    } catch (_) {
      if (pending === controller) progress.textContent = '暂时无法读取设置。切换视图后可重试。';
    } finally {
      if (pending === controller) pending = null;
    }
  }
  function visible(show) {
    for (const id of ['results-list-head','week-pages','results-list-footer','results-feed']) $(id).hidden = show;
    for (const id of ['results-settings-menu','results-settings-content']) $(id).hidden = !show;
    if (show) $('source-filters').hidden = true;
    $('reader').setAttribute('aria-labelledby', show ? 'results-settings-heading' : 'reading-date');
  }
  function hide() {
    active = false; directoryTask.abort(); deactivate(); visible(false); localVisible.clear();
    personalNav?.remove(); operatorNav?.remove();
    if (accountModelPanel) accountModelPanel.hidden = true;
    if (moduleNav) moduleNav.hidden = true;
    for (const [id, anchor] of localLinks) {
      anchor.removeAttribute('aria-current');
      const panel = panels.get(id);
      if (panel) panel.hidden = true;
    }
  }
  const moduleEndpoint = '/v1/settings/module-controls';
  const modelEndpoint = '/v1/settings/account-model';
  const accountsEndpoint = '/v1/settings/accounts';
  const systemEndpoint = '/v1/settings/system';
  const modelID = value => typeof value === 'string' && /^[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,127}$/.test(value) &&
    !value.includes('://') && !/[^A-Za-z0-9_.:/@+-]/.test(value);
  const tokenFormat = /^[A-Za-z0-9_-]{43}$/;
  const revisionOK = n => Number.isSafeInteger(n) && n >= 1 && n <= 2147483647;
  const categoryLabels = {collection:'采集渠道', preprocessing:'预处理', application:'应用', client_support:'客户端辅助服务', extraction:'提取', core:'基础服务'};
  const readiness = new Map([
    ['configuration_conflict', '已保存参数与当前模块声明不兼容，修复前不可用'], ['dependency_unavailable', '依赖未安装、未获准或未启用'], ['view_available', '页面已提供'], ['admission_configured', '已配置接收（非健康检查）'],
    ['module_ready', '模块已就绪'], ['runtime_not_ready', '运行未就绪'],
    ['runtime_not_configured', '未配置运行环境'], ['runtime_not_observed', '未观测到运行状态']
  ]);

  async function request(path, token, signal, body, {method = body === undefined ? 'GET' : 'PUT', raw = false} = {}) {
    if (typeof token !== 'string' || token.length !== 43 || !tokenFormat.test(token)) throw {status:401};
    const headers = {Accept:'application/json', Authorization:'Bearer ' + token};
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    // The browser supplies Origin for same-origin JSON writes. Never send a secret in a URL.
    const res = await win.fetch(path, {method, headers,
      body: raw ? body : body === undefined ? undefined : JSON.stringify(body), mode:'same-origin', redirect:'error',
      credentials:'omit', cache:'no-store', referrerPolicy:'no-referrer', signal});
    if (!res.ok) {
      const data = [403, 409, 422].includes(res.status) ? await res.json().catch(() => null) : null;
      throw {status:res.status, code:data?.code};
    }
    return raw ? res.text() : res.json();
  }

  function mountMyDevices() {
    const add = $('my-devices-add'), refresh = $('my-devices-refresh');
    const type = $('my-devices-type');
    const status = $('my-devices-status'), list = $('my-devices-list');
    const invitation = $('my-devices-invitation'), code = $('my-devices-code');
    const qr = $('my-devices-qr'), lifetime = new AbortController(), operation = task();
    let expiry;
    function clearInvitation() {
      if (expiry !== undefined) win.clearTimeout(expiry);
      expiry = undefined; code.value = ''; invitation.hidden = true; qr.hidden = true;
      qr.width = 240; // Drop the previous raster as well as the invitation text.
    }
    function run(work, success, writing = false) {
      if (operation.busy()) return;
      type.disabled = add.disabled = true; refresh.disabled = true;
      void operation.run(work, result => {
        success(result); refresh.disabled = false; type.disabled = add.disabled = false;
      }, error => {
        status.textContent = error?.status === 404 && !writing
          ? '当前实例未启用设备配对。' : error?.code === 'busy'
          ? '还有配对进行中，请稍后重试。' : errorMessage(error, writing);
        refresh.disabled = false; type.disabled = add.disabled = error?.status === 404 || error?.status === 401;
      });
    }
    function show() {
      const token = getAccountToken();
      run(signal => request('/v1/devices', token, signal), data => {
        if (!Array.isArray(data?.devices)) throw Error();
        list.replaceChildren();
        for (const row of data.devices) {
          if (typeof row?.device_id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(row.device_id)) continue;
          const item = element('li', `${row.name || '设备'} · ${row.device_type === 'desktop' ? '电脑' : '手机'} `);
          item.append(button('撤销', () => {
            if (!win.confirm('撤销后，这台设备不能继续上传。确认撤销？')) return;
            run(signal => request('/v1/devices/' + row.device_id, getAccountToken(), signal, undefined,
              {method:'DELETE'}), () => { item.remove(); status.textContent = '设备已撤销。'; }, true);
          }));
          list.append(item);
        }
        status.textContent = list.childElementCount ? '已读取配对设备。' : '尚未配对设备。';
      });
    }
    type.addEventListener('change', () => { clearInvitation(); status.textContent = ''; }, {signal:lifetime.signal});
    add.addEventListener('click', () => {
      clearInvitation();
      const desktop = type.value === 'desktop';
      run(signal => request('/v1/devices/invitations', getAccountToken(), signal, desktop ? {device_type:'desktop'} : {}, {method:'POST'}), data => {
        if (typeof data?.link !== 'string' || !data.link.startsWith('ear-device-pair:?')) throw Error();
        code.value = data.link;
        const matrix = data.qr;
        if (Array.isArray(matrix) && matrix.length > 0 && matrix.length <= 177 &&
            matrix.every(row => typeof row === 'string' && row.length === matrix.length && /^[01]+$/.test(row))) {
          const pixels = Math.max(1, Math.floor(240 / matrix.length));
          qr.width = qr.height = pixels * matrix.length;
          const ctx = qr.getContext('2d');
          if (ctx) {
            ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, qr.width, qr.height); ctx.fillStyle = '#000';
            matrix.forEach((row, y) => [...row].forEach((bit, x) => {
              if (bit === '1') ctx.fillRect(x * pixels, y * pixels, pixels, pixels);
            }));
            qr.hidden = false;
          }
        }
        invitation.hidden = false;
        status.textContent = desktop ? '在支持 EarLink 材料提交的电脑端粘贴配对码，完成后刷新设备列表。' : '在 EarRecorder 扫码或粘贴配对码，完成后刷新设备列表。';
        const expires = typeof data.expires_at === 'number' ? data.expires_at * 1000 : Date.parse(data.expires_at);
        expiry = win.setTimeout(() => {
          clearInvitation(); status.textContent = '邀请已过期，请重新生成。';
        }, Number.isFinite(expires) ? Math.max(0, Math.min(300000, expires - Date.now())) : 120000);
      }, true);
    }, {signal:lifetime.signal});
    refresh.addEventListener('click', show, {signal:lifetime.signal});
    function hide() {
      operation.abort(); clearInvitation(); list.replaceChildren(); status.textContent = '';
      add.disabled = true;
    }
    show();
    return {show, hide, destroy() { hide(); lifetime.abort(); }};
  }

  function mountDeviceExchange() {
    const id = key => $('exchange-' + key);
    const root = '/v1/admin/device-exchange/', op = task(), lifetime = new AbortController();
    const events = {signal:lifetime.signal};
    const form = id('form'), mode = id('mode'), url = id('url'), port = id('port');
    const action = id('action'), key = id('key'), status = id('status');
    let saved = null;
    function originOK(value, legacy = false) {
      if (typeof value !== 'string' || /[^!-~]/.test(value) || !/^https?:\/\/[^\s/?#%@\\]+\/?$/.test(value)) return false;
      try { const u = new URL(value); return u.protocol === 'https:' || legacy && u.protocol === 'http:'; }
      catch (_) { return false; }
    }
    const portOK = p => p === null || Number.isInteger(p) && p > 0 && p <= 65535;
    const relayOK = r => r && (r.url === null || originOK(r.url, true)) && portOK(r.quic_port) && typeof r.token_configured === 'boolean';
    function addresses(data) {
      if (!originOK(data.origin) || !originOK(data.public_origin)) throw Error();
      id('origin').textContent = data.origin; id('public').textContent = data.public_origin;
      id('warning').hidden = new URL(data.origin).origin === new URL(data.public_origin).origin;
    }
    function inputs() {
      const enabled = mode.value === 'custom';
      id('relay-fields').hidden = !enabled;
      url.disabled = port.disabled = action.disabled = !enabled;
      const replace = enabled && action.value === 'replace';
      id('key-field').hidden = !replace; key.disabled = !replace;
      if (!replace) key.value = '';
    }
    function validateSettings(data) {
      if (!Number.isSafeInteger(data?.revision) || data.revision < 0 || !relayOK(data.relay) || !relayOK(data.effective_relay) ||
          typeof data.allow_new_pairing !== 'boolean' || typeof data.restart_required !== 'boolean') throw Error();
      if (!originOK(data.origin) || !originOK(data.public_origin)) throw Error();
    }
    function paint(data, wrote) {
      validateSettings(data);
      addresses(data);
      id('save-apply').hidden = id('apply-help').hidden = !moduleView;
      // Keep only the nonsecret fields actually required for editing. Never restore a token.
      const r = data.relay, effective = data.effective_relay;
      saved = {revision:data.revision, pending:data.restart_required, pairing:data.allow_new_pairing, url:r.url, port:r.quic_port, hasToken:r.token_configured};
      id('pairing').checked = saved.pairing; mode.value = r.url ? 'custom' : 'off';
      url.value = r.url ?? ''; port.value = r.quic_port === null ? '' : String(r.quic_port);
      action.value = 'keep'; key.value = ''; inputs();
      id('token-status').textContent = r.token_configured ? '已有凭据，不显示其内容。' : '尚未配置中继凭据。';
      id('effective').textContent = effective.url
        ? `${effective.url} · QUIC ${effective.quic_port ?? '默认端口'} · ${effective.token_configured ? '已配置凭据' : '无凭据'}` : '不使用中继。';
      id('content').hidden = false; id('fields').disabled = false; id('check').disabled = false; id('refresh').disabled = false;
      id('apply').textContent = data.restart_required ? '中继设置待重启设备交换服务后生效。' : '已保存设置与当前运行设置一致。';
      status.textContent = wrote ? '已保存。新配对策略立即生效。' : '已读取实例设置。';
    }
    function invalidate() {
      saved = null; key.value = ''; id('content').hidden = true; id('fields').disabled = true;
      id('check').disabled = true; id('report').replaceChildren(); id('warning').hidden = true;
    }
    function pause(signal) {
      return new Promise((resolve, reject) => {
        signal.throwIfAborted();
        const timer = win.setTimeout(() => { signal.removeEventListener('abort', cancel); resolve(); }, 500);
        function cancel() { win.clearTimeout(timer); reject(Error()); }
        signal.addEventListener('abort', cancel, {once:true});
      });
    }
    function submit(body, apply = false, mayRestart = false) {
      if (op.busy()) return;
      const writing = body !== undefined, token = managedAccess.getToken();
      const expected = saved?.revision, worker = moduleView?.revision;
      let persisted = false, restarting = false;
      invalidate(); id('refresh').disabled = true;
      status.textContent = writing ? '正在保存设置…' : '正在读取设置…';
      void op.run(async signal => {
        const data = await request(root + 'settings', token, signal, body);
        signal.throwIfAborted();
        if (!apply) return data;
        validateSettings(data);
        if (data.revision !== expected + (writing ? 1 : 0)) throw {status:409};
        persisted = true;
        if (!data.restart_required) return data;
        if (!mayRestart) throw Error();
        // Only the explicit second button can issue a restart. Use the original
        // host revision, never a refreshed revision or another login's authority.
        if (!Number.isSafeInteger(worker) || token !== managedAccess.getToken()) throw Error();
        restarting = true; lockModule();
        id('lifecycle-status').textContent = '正在请求重启设备交换模块…';
        status.textContent = '设置已保存，正在等待模块重启并核对生效状态…';
        let state = await request(root + 'module', token, signal, {revision:worker, action:'restart'});
        for (;;) {
          signal.throwIfAborted();
          validateModule(state);
          if (!state.enabled || state.revision !== worker + 1) throw {status:409};
          if (state.observed?.revision === state.revision) {
            try {
              const live = await request(root + 'settings', token, signal);
              signal.throwIfAborted();
              validateSettings(live);
              if (live.revision !== data.revision) throw {status:409};
              if (live.restart_required || ['url','quic_port','token_configured'].some(
                field => live.effective_relay[field] !== data.relay[field])) throw Error();
              paintModule(state);
              return live;
            } catch (error) {
              if (error?.status !== 503) throw error;
            }
          }
          // Read-only retries: never replay the save or restart on a timeout.
          await pause(signal);
          state = await request(root + 'module', token, signal);
        }
      }, data => {
        paint(data, writing);
        if (apply) status.textContent = restarting
          ? '已保存并应用。设备交换模块已重启，请使用新生成的配对码。'
          : '已保存并应用。无需重启模块。';
      }, error => {
        invalidate(); id('refresh').disabled = false;
        if (restarting) id('lifecycle-status').textContent = '未能确认本次重启结果。';
        status.textContent = persisted
          ? (error?.status === 409 ? '设置已保存，但修订已变化。请重新读取设置并核对运行值。'
            : '设置已保存，尚未确认生效。请重新读取设置，不要重复提交。')
          : errorMessage(error, writing, true);
        managedAccess.onFailure?.(error);
      }, apply ? 35000 : 15000);
    }
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (!saved || op.busy()) return;
      const body = {revision:saved.revision};
      if (id('pairing').checked !== saved.pairing) body.allow_new_pairing = id('pairing').checked;
      const enabled = mode.value === 'custom';
      const nextURL = enabled ? url.value.trim() : null;
      const nextPort = enabled && port.value !== '' ? Number(port.value) : null;
      const changed = nextURL !== saved.url || nextPort !== saved.port;
      if (changed || enabled && action.value !== 'keep') {
        const tokenAction = enabled ? action.value : 'clear';
        if (enabled && (!originOK(nextURL) || nextURL.length > 512 || !portOK(nextPort))) {
          status.textContent = '请输入有效的 HTTPS 中继地址（不含路径、账号或参数），端口可留空或填 1–65535。'; return;
        }
        if (changed && saved.hasToken && tokenAction === 'keep') {
          status.textContent = '更换中继地址或端口时，须在高级设置中明确清除或替换原凭据。'; id('advanced').open = true; return;
        }
        if (!['keep','replace','clear'].includes(tokenAction) || tokenAction === 'replace' &&
            (!key.value.length || key.value.length > 2048 || /[^!-~]/.test(key.value))) {
          status.textContent = '中继凭据应为 1–2048 个可见 ASCII 字符且不含空格。'; return;
        }
        if (saved.hasToken && tokenAction === 'clear' && !win.confirm('确认清除已保存的中继凭据？')) return;
        body.relay = {url:nextURL, quic_port:nextPort, token_action:tokenAction};
        if (tokenAction === 'replace') body.relay.token = key.value;
      }
      const apply = event.submitter === id('save-apply');
      if (apply && (!moduleView || id('restart').disabled)) return;
      const dirty = Object.keys(body).length > 1;
      if (!dirty && !(apply && saved.pending)) { status.textContent = '没有待保存的修改。'; return; }
      const mayRestart = apply && (saved.pending || !!body.relay);
      if (mayRestart &&
          !win.confirm('如需重启设备交换模块，将中断当前设备连接并使未完成的邀请失效。继续保存并应用？')) return;
      submit(dirty ? body : undefined, apply, mayRestart);
    }, events);
    mode.addEventListener('change', inputs, events); action.addEventListener('change', inputs, events);
    const moduleTask = task(), actions = ['enable', 'disable', 'restart'];
    let moduleView = null;
    function lockModule() {
      moduleView = null;
      for (const action of actions) id(action).disabled = true;
    }
    function validateModule(data) {
      const valid = row => row && Number.isSafeInteger(row.revision) && row.revision >= 0 && typeof row.enabled === 'boolean';
      const receipt = data?.observed;
      if (!valid(data) || !(receipt === null || valid(receipt) && receipt.revision <= data.revision &&
          (receipt.revision !== data.revision || receipt.enabled === data.enabled))) throw Error();
    }
    function paintModule(data) {
      const receipt = data.observed;
      id('lifecycle').hidden = false; moduleView = data;
      const acknowledged = receipt?.revision === data.revision;
      id('lifecycle-status').textContent = acknowledged
        ? (data.enabled ? '宿主已确认此版本的模块启动。' : '宿主已确认模块停用。')
        : data.revision === 0 && !data.enabled ? '尚未启用。'
        : `已请求${data.enabled ? '启动' : '停用'}，等待宿主确认。请重新读取设置。`;
      id('enable').disabled = data.enabled; id('disable').disabled = !data.enabled;
      id('restart').disabled = !data.enabled || !acknowledged; id('refresh').disabled = false;
    }
    function moduleRequest(action) {
      if (moduleTask.busy() || op.busy() || (action && (!moduleView || id(action).disabled))) return;
      const command = action ? {revision:moduleView.revision, action} : undefined;
      if (action && action !== 'enable' && !win.confirm('此操作将中断正在进行的设备连接。继续？')) return;
      lockModule(); invalidate(); status.textContent = ''; id('refresh').disabled = true;
      void moduleTask.run(signal => request(root + 'module', managedAccess.getToken(), signal, command), data => {
        validateModule(data);
        paintModule(data);
        if (data.enabled && data.observed?.revision === data.revision) submit();
      }, error => {
        lockModule(); id('refresh').disabled = false;
        if (!command && error?.status === 404) { id('lifecycle').hidden = true; submit(); return; }
        id('lifecycle').hidden = false;
        id('lifecycle-status').textContent = errorMessage(error, !!command, true);
        managedAccess.onFailure?.(error);
      });
    }
    for (const action of actions) id(action).addEventListener('click', () => moduleRequest(action), events);
    id('refresh').addEventListener('click', () => moduleRequest(), events);
    id('check').addEventListener('click', () => {
      if (!saved || op.busy()) return;
      const relayStates = new Map([['disabled','未使用中继'],['tls_ok','TLS 可连接'],['tcp_ok','仅确认 TCP 可连接'],['unreachable','无法连接']]);
      id('report').replaceChildren(); id('fields').disabled = id('check').disabled = id('refresh').disabled = true;
      status.textContent = '正在检查当前生效的连接…';
      function unlock() { id('fields').disabled = id('check').disabled = id('refresh').disabled = false; }
      void op.run(signal => request(root + 'check', managedAccess.getToken(), signal, {}, {method:'POST'}), data => {
        if (data?.service !== 'running' || !relayStates.has(data.relay) || !['unknown','not_applicable'].includes(data.admission) || data.end_to_end !== 'not_tested') throw Error();
        addresses(data);
        for (const text of [id('warning').hidden ? '配对入口：地址配置一致，未验证外网可达性。' : '配对入口：地址配置不一致。',
          '设备交换服务：正在运行。', `服务端到中继：${relayStates.get(data.relay)}。`,
          `中继准入：${data.admission === 'unknown' ? '未知，需在中继端确认' : '不适用'}。`, '设备端到端上传：未测试。']) {
          id('report').append(element('li', text));
        }
        status.textContent = '当前连接检查已完成。'; unlock();
      }, error => {
        if ([401,403,404].includes(error?.status)) invalidate(); else unlock();
        id('refresh').disabled = false; status.textContent = errorMessage(error, false, true); managedAccess.onFailure?.(error);
      });
    }, events);
    function hide() {
      moduleTask.abort(); lockModule(); id('lifecycle').hidden = true; id('lifecycle-status').textContent = '';
      op.abort(); invalidate(); id('refresh').disabled = false; status.textContent = '';
      url.value = port.value = ''; id('pairing').checked = false; action.value = 'keep'; mode.value = 'off'; inputs();
      id('advanced').open = false;
      for (const name of ['public','origin','effective','apply','token-status']) id(name).textContent = '';
    }
    moduleRequest();
    return {show:() => moduleRequest(), hide, destroy() { hide(); lifetime.abort(); }};
  }

  // Each panel has one in-flight operation. Check the lifetime again after the
  // entire response is decoded: abort alone cannot revoke an already-buffered body.
  function task() {
    let pending = null;
    return {
      busy: () => pending !== null,
      abort() { pending?.abort(); pending = null; },
      async run(work, success, failure, timeout = 15000) {
        if (pending) return;
        const controller = pending = new AbortController();
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(timeout)]);
        try {
          const data = await work(signal);
          if (pending !== controller) return;
          if (signal.aborted) throw Error();
          success(data);
        } catch (error) {
          if (pending === controller) {
            controller.abort(); // Cancel any sibling detail reads on failure.
            failure(error);
          }
        } finally {
          if (pending === controller) pending = null;
        }
      }
    };
  }

  function element(tag, text, cls) {
    const node = doc.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function button(text, action) {
    const node = element('button', text); node.type = 'button';
    node.addEventListener('click', action);
    return node;
  }
  function errorMessage(error, writing, system = false) {
    if (error?.status === 401) return '令牌无效或已撤销，请重新连接。';
    if (error?.status === 403) return '权限不足，或请求未获允许。';
    if (error?.status === 404) return system ? '当前部署未接通此系统设置，请联系部署管理员。' : '此设置未开放或已不可用。';
    if (error?.status === 409) {
      if (['module_revision_exhausted', 'account_model_revision_exhausted'].includes(error.code)) {
        return '修订已达到上限，未保存。';
      }
      return '修订已变化，未保存。请重新读取并核对后再修改。';
    }
    if (error?.status === 422) {
      if (error.code === 'account_model_base_not_approved') return '当前部署不允许此地址。请重新读取，核对允许的地址后再保存。';
      if (error.code === 'account_model_key_required') return '此操作需要新的 API 密钥。请重新读取后再修改。';
      return '输入不符合要求，未保存。请重新读取并核对后再修改。';
    }
    return writing ? '无法确认保存结果。请重新读取，不要直接重试保存。' : '暂时无法读取设置，请重试。';
  }

  function validRow(row, scope) {
    return row && typeof row.id === 'string' && /^[a-z][a-z0-9_]{0,54}$/.test(row.id) &&
      !/[^a-z0-9_]/.test(row.id) && typeof row.category === 'string' && Object.hasOwn(categoryLabels, row.category) &&
      typeof row.name === 'string' && typeof row.description === 'string' &&
      typeof row.enabled === 'boolean' && revisionOK(row.revision) &&
      (scope === 'global'
        ? row.effective_enabled === null && row.ready === null && row.readiness === null
        : typeof row.effective_enabled === 'boolean' && typeof row.ready === 'boolean' && readiness.has(row.readiness));
  }

  const isRecord = value => value && typeof value === 'object' && !Array.isArray(value);
  function validValue(spec, value) {
    if (spec.type === 'boolean') return typeof value === 'boolean';
    if (spec.type === 'string') {
      if (typeof value !== 'string' || !value.isWellFormed()) return false;
      const length = [...value].length;
      return length >= (spec.min_length ?? 0) && length <= (spec.max_length ?? 512) &&
        (!spec.choices || spec.choices.includes(value));
    }
    return (spec.type === 'integer' ? Number.isSafeInteger(value) : Number.isFinite(value)) &&
      (spec.min === undefined || value >= spec.min) && (spec.max === undefined || value <= spec.max);
  }
  function validDetail(row, summary, scope) {
    if (row?.scope !== scope || !validRow(row, scope) || row.id !== summary.id || row.category !== summary.category ||
        !isRecord(row.fields) || !isRecord(row.values)) return false;
    const keys = Object.keys(row.fields);
    return keys.length <= 16 && keys.length === Object.keys(row.values).length &&
      row.has_fields === !!keys.length && row.effective_revision === null &&
      (keys.length ? ['host_not_wired','provided_on_claim','scheduled_placement','bound_module_read'].includes(row.apply_status) : row.apply_status === 'not_applicable') &&
      keys.every(key => {
        const spec = row.fields[key];
        return /^[a-z][a-z0-9_]{0,54}$/.test(key) && !/[^a-z0-9_]/.test(key) && Object.hasOwn(row.values, key) && isRecord(spec) &&
          ['boolean', 'integer', 'number', 'string'].includes(spec.type) &&
          ['live', 'restart'].includes(spec.apply) && typeof spec.label === 'string' && typeof spec.description === 'string' &&
          (spec.choices === undefined || (spec.type === 'string' && Array.isArray(spec.choices) && spec.choices.length > 0 &&
            spec.choices.every(choice => typeof choice === 'string'))) &&
          validValue(spec, spec.default) && validValue(spec, row.values[key]);
      }) && row.restart_required === keys.some(key => row.fields[key].apply === 'restart');
  }
  // The module list is scoped and authorized by the server. Never infer system
  // settings from a module ID, a custom view, or account-editable parameters.
  function systemItem(moduleId) { return systemPrefix + moduleId; }
  function ensureSystemItem(moduleId, name = moduleId) {
    const id = systemItem(moduleId);
    let entry = systemLinks.get(id);
    if (!entry) {
      const cell = element('li'), anchor = element('a', undefined, 'day');
      anchor.id = id + '-link'; anchor.href = itemHref(id);
      anchor.addEventListener('click', event => {
        if (!localVisible.has(id) || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault(); navigate(id);
      });
      const panel = element('article', undefined, 'settings-panel production-settings');
      panel.dataset.settingId = id; panel.hidden = true;
      const heading = element('h2'); heading.id = id + '-heading'; panel.setAttribute('aria-labelledby', heading.id);
      panel.append(heading); $('results-settings-content').append(panel); cell.append(anchor); systemNav.append(cell);
      localLinks.set(id, anchor); panels.set(id, panel);
      mounts.set(id, p => mountModuleControls(p, {system:true, moduleId, getToken:managedAccess.getToken}));
      entry = {cell, anchor, heading}; systemLinks.set(id, entry);
    }
    if (name !== moduleId || !entry.heading.textContent) entry.heading.textContent = entry.anchor.textContent = name + ' · 系统参数';
    entry.anchor.href = itemHref(id); localVisible.add(id);
  }
  function discoverSystemItems() {
    if (!systemNav || directoryLoaded || directoryTask.busy()) return;
    systemStatus.hidden = true;
    void directoryTask.run(signal => request(systemEndpoint + '/module-controls', managedAccess.getToken(), signal).then(data => {
      if (data?.scope !== 'global' || !Array.isArray(data.modules) || data.modules.length > 32 ||
          !data.modules.every(row => validRow(row, 'global') && typeof row.has_fields === 'boolean') ||
          new Set(data.modules.map(row => row.id)).size !== data.modules.length) throw Error();
      return data.modules;
    }), modules => {
      directoryLoaded = true;
      for (const row of modules) if (row.has_fields) ensureSystemItem(row.id, row.name);
      paint();
    }, error => {
      systemStatus.textContent = '模块系统参数目录：' + errorMessage(error, false, true);
      systemStatus.hidden = false;
    });
  }
  function fieldControl(key, spec, value) {
    const choices = spec.choices;
    const control = element(choices ? 'select' : spec.type === 'string' ? 'textarea' : 'input');
    control.dataset.policyField = key;
    if (choices) {
      const accelerator = key === 'moss_device' && choices.includes('npu');
      const captions = {cpu:'CPU', cuda:accelerator ? '优先使用发行包加速器（CUDA / 昇腾）' : 'GPU (CUDA)', npu:'昇腾 NPU'};
      for (const choice of choices) {
        const option = element('option', Object.hasOwn(captions, choice) ? captions[choice] : choice);
        option.value = choice; control.append(option);
      }
    } else if (spec.type === 'boolean') {
      control.type = 'checkbox'; control.checked = value;
    } else if (spec.type === 'string') {
      control.rows = 2;
    } else {
      control.type = 'number'; control.step = 'any'; control.required = true;
      if (spec.min !== undefined) control.min = spec.min;
      if (spec.max !== undefined) control.max = spec.max;
    }
    if (spec.type !== 'boolean') control.value = value;
    return control;
  }
  function fieldValue(control, spec, original, initialText) {
    if (spec.type === 'boolean') return control.checked;
    if (spec.type === 'string') {
      if (spec.choices && control.selectedIndex === -1) return undefined;
      // Textareas normalize line endings; don't alter an untouched saved value.
      return control.value === initialText ? original : control.value;
    }
    return control.valueAsNumber;
  }
  const uncertain = error => !error?.status || error.status >= 500 || error.status === 409;

  function mountModuleControls(panel, {category, getToken, adminForm, adminInput, disconnect, system = false, moduleId}) {
    const operation = task(), lifetime = new AbortController();
    const admin = system || !!adminForm, scope = admin ? 'global' : 'account';
    const endpoint = system ? systemEndpoint + '/module-controls' : moduleEndpoint;
    const slot = element('div', undefined, 'production-settings');
    const status = element('p'); status.setAttribute('role', 'status');
    const refresh = button('重新读取', () => load()); refresh.hidden = true;
    const rows = element('div');
    const help = panel.querySelector('[data-legacy-module-help]');
    if (help) help.hidden = true;
    if (!admin) slot.append(element('p', '账号开关、实际策略和运行状态分别显示。启用不代表模块已就绪。', 'subtle'));
    slot.append(status, refresh, rows); panel.append(slot);
    let adminToken = null, writable = false, confirmed = [];
    const rowControls = () => rows.querySelectorAll('button, input, select, textarea');

    function clear(message, showPrompt = true) {
      operation.abort(); writable = false; confirmed = []; rows.replaceChildren(); refresh.hidden = true; refresh.disabled = false;
      status.textContent = message;
      if (adminForm) {
        adminToken = null; adminInput.value = ''; adminForm.hidden = !showPrompt; disconnect.hidden = true;
      }
    }
    function failed(error, writing) {
      const message = errorMessage(error, writing, system);
      if (admin && [401, 403, 404].includes(error?.status)) {
        clear(message, error.status !== 404);
        if (system) managedAccess.onFailure?.(error);
        return;
      }
      const keep = confirmed.length > 0 && uncertain(error);
      if (keep) draw(confirmed, false);
      else { confirmed = []; rows.replaceChildren(); }
      refresh.hidden = [401, 403, 404].includes(error?.status); refresh.disabled = false;
      status.textContent = message + (keep ? ' 当前显示上次确认的设置。' : '');
    }
    function panelCategory(row) {
      if (row.id === 'activity' && row.category === 'extraction' && category !== 'extraction') {
        return 'application';
      }
      return row.category;
    }
    function draw(modules, editable = true) {
      rows.replaceChildren();
      for (const key of category ? [category] : Object.keys(categoryLabels)) {
        const list = element('ul', undefined, 'policy-list');
        for (const row of modules.filter(row => panelCategory(row) === key)) list.append(renderRow(row));
        if (list.childElementCount) {
          if (!category) rows.append(element('h3', categoryLabels[key]));
          rows.append(list);
        }
      }
      status.textContent = rows.childElementCount ? '已读取模块设置。' : '此分类没有已接入管理的模块。';
      confirmed = modules; writable = editable;
      if (!editable) for (const control of rowControls()) control.disabled = true;
      refresh.hidden = false; refresh.disabled = false;
    }
    function renderRow(row, draft) {
      const item = element('li', undefined, 'policy-row');
      item.dataset.policyModule = row.id;
      const state = element('dl', undefined, 'policy-state');
      const field = (name, value) => state.append(element('dt', name), element('dd', value));
      field(admin ? '全局策略' : '账号开关', row.enabled ? (admin ? '允许' : '已启用') : (admin ? '禁止' : '已停用'));
      if (row.site_disabled === true) {
        field('实例状态', '已安装，等待管理员在服务器启用。账号偏好会保留。');
      } else if (!admin) {
        field('实际策略', row.effective_enabled ? '已启用' : row.readiness === 'configuration_conflict' ? '等待修复不兼容参数' : row.readiness === 'dependency_unavailable' ? '依赖不可用' : row.enabled ? '被全局策略阻止' : '未启用');
        field('运行状态', readiness.get(row.readiness));
        if (row.readiness === 'dependency_unavailable' && Array.isArray(row.unavailable_dependencies)) field('不可用的依赖', row.unavailable_dependencies.join('、'));
      }
      const action = admin ? (row.enabled ? '全局禁止' : '全局允许') : (row.enabled ? '停用' : '启用');
      const toggle = button(action, () => save(toggle));
      toggle.setAttribute('aria-label', `${action}：${row.name}`);
      const title = row.id === 'activity' && row.category === 'extraction'
        ? '活动与笔记 · 活动提取与生成' : row.name;
      item.append(element(category ? 'h3' : 'h4', title), element('p', row.description, 'subtle'), state, toggle);
      if (row.switch_owner === 'activity_notes') {
        toggle.remove();
        item.append(element('p', '启停跟随「活动与笔记」应用。', 'subtle'));
      }
      if (moduleId) {
        toggle.remove();
        if (!row.has_fields) item.append(element('p', '当前模块没有可编辑的系统参数。'));
      } else if (managedMode && localVisible.has(systemModelId) && (admin ? row.has_fields : row.has_system_fields)) {
        item.append(button('模块系统参数（管理员）', () => navigate(systemItem(row.id))));
      }
      const inputs = new Map();
      if (row.has_fields) {
        const form = element('form', undefined, 'policy-parameters');
        form.method = 'post'; form.autocomplete = 'off'; form.noValidate = true;
        const group = element('fieldset'); group.append(element('legend', '模块参数'));
        for (const [key, spec] of Object.entries(row.fields)) {
          const control = fieldControl(key, spec, row.values[key]);
          const initialText = control.value;
          if (draft?.has(key)) {
            if (spec.type === 'boolean') control.checked = draft.get(key);
            else control.value = draft.get(key);
          }
          inputs.set(key, {control, spec, initialText});
          const wrap = element('div', undefined, 'policy-field');
          const label = element('label', spec.label + (row.apply_status === 'scheduled_placement' ? '（下次任务）' : spec.apply === 'restart' ? '（宿主接入后需重启）' : '') +
            (spec.type === 'boolean' ? ' ' : ''));
          label.append(control);
          wrap.append(label, element('p', spec.description, 'subtle')); group.append(wrap);
        }
        group.append(element('p', row.apply_status === 'scheduled_placement' ? '下次任务会绑定这份配置；执行宿主必须支持所选参数。保存不代表已经采用，实际版本以任务结果为准。' : row.apply_status === 'bound_module_read' ? '模块可在任务开始时读取账号绑定的参数；保存不等于已采用。' : row.apply_status === 'provided_on_claim' ? '成功领取新任务时会收到本次参数快照；是否实际应用由模块负责。' : row.restart_required
          ? '参数仅保存，宿主尚未接入，当前未应用。仅重启现有模块不会应用这些参数。'
          : '参数仅保存，宿主尚未接入，当前未应用。', 'subtle policy-apply-status'));
        const submit = element('button', '保存参数'); submit.type = 'submit';
        group.append(submit); form.append(group); item.append(form);
        form.addEventListener('submit', event => {
          event.preventDefault();
          if (!writable || operation.busy() || !rows.contains(item)) return;
          const values = {};
          for (const [key, {control, spec, initialText}] of inputs) {
            const value = fieldValue(control, spec, row.values[key], initialText);
            if (!validValue(spec, value)) {
              status.textContent = `请为「${spec.label}」输入符合类型和范围的值。`;
              control.focus(); return;
            }
            values[key] = value;
          }
          if (!admin && row.id === 'activity' && row.category === 'extraction' &&
              values.allow_model_calls === true && (values.window_start || values.window_end) &&
              ui.windowMicros({start:values.window_start,end:values.window_end}) === null) {
            status.textContent = '请填写先后有序的 UTC 授权起止时间（以 Z 结尾）。';
            inputs.get('window_end').control.focus(); return;
          }
          save(submit, values);
        });
      }
      // Only a personal trusted worker can project a saved action. The browser
      // never receives a command, callback URL, Storage token or model credential.
      const act = row.manual_task;
      if (!admin && row.category === 'extraction' && row.effective_enabled && act?.kind === 'extract' &&
          revisionOK(act.global_revision) && ui.windowMicros(act.interval) !== null) {
        const directSavedWindow = ui.fitsManualWindow(act.interval,row.manual_extract_max_seconds);
        const maxLabel = ui.windowLabel(ui.manualWindowSeconds(row.manual_extract_max_seconds));
        const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-7[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/;
        const report = element('p'); report.setAttribute('role', 'status');
        const buildTicket = (requestId, interval) => ({request_id:requestId, confirm:true,
          expected_revision:row.revision, global_revision:act.global_revision,
          interval:{start:interval.start,end:interval.end}});
        const storedInterval = act.requested_interval && ui.windowMicros(act.requested_interval) !== null
          ? act.requested_interval : act.interval;
        let ticket = uuid.test(act.request_id) && ui.fitsManualWindow(storedInterval,row.manual_extract_max_seconds)
          ? buildTicket(act.request_id, storedInterval) : undefined;
        let feedbackId = ticket && uuid.test(act.feedback_id) ? act.feedback_id : undefined;
        let startInput, endInput;
        if (!directSavedWindow) {
          const now = new Date();
          const dayStart = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate()));
          const dayEnd = new Date(dayStart.getTime() + 86400000);
          const initInterval = ticket ? ticket.interval : {start:dayStart.toISOString().replace('.000Z','Z'), end:dayEnd.toISOString().replace('.000Z','Z')};
          startInput = doc.createElement('input'); startInput.type = 'text'; startInput.maxLength = 32;
          startInput.value = initInterval.start; startInput.dataset.extractField = 'start';
          endInput = doc.createElement('input'); endInput.type = 'text'; endInput.maxLength = 32;
          endInput.value = initInterval.end; endInput.dataset.extractField = 'end';
          startInput.disabled = endInput.disabled = !!ticket;
        }
        const withinScope = candidate => {
          const span = ui.windowMicros(candidate);
          if (span === null || !ui.fitsManualWindow(candidate,row.manual_extract_max_seconds)) return false;
          // Both act.interval and candidate are valid positive UTC intervals; a <= c iff !(c < a).
          return ui.windowMicros({start:candidate.start,end:act.interval.start}) === null &&
            ui.windowMicros({start:act.interval.end,end:candidate.end}) === null;
        };
        const defaultSubmitText = directSavedWindow ? '按已保存区间提取' : '按所选子区间提取';
        const submitJob = button(defaultSubmitText, () => {
          if (!writable || operation.busy() || !rows.contains(item) || feedbackId) return;
          const chosen = ticket ? ticket.interval : directSavedWindow ? act.interval : {start:startInput.value.trim(), end:endInput.value.trim()};
          if (!withinScope(chosen)) {
            report.textContent = `请填写授权范围内先后有序的 UTC 提取区间；单次最长 ${maxLabel}。`;
            endInput?.focus(); return;
          }
          const chosenLabel = `${chosen.start} — ${chosen.end} (UTC)`;
          if (!win.confirm(`确认将此账号区间 ${chosenLabel} 的转写发给批准的模型并生成活动与笔记？未保存的编辑不会生效。`)) return;
          if (!ticket) {
            const bytes = win.crypto.getRandomValues(new Uint8Array(16));
            let now = Date.now(); for (let i=5; i>=0; i--, now=Math.floor(now/256)) bytes[i]=now%256;
            bytes[6]=(bytes[6]&15)|0x70; bytes[8]=(bytes[8]&63)|0x80;
            const hex=Array.from(bytes,x=>x.toString(16).padStart(2,'0')).join('');
            ticket=buildTicket([hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20)].join('-'), chosen);
            if (startInput && endInput) startInput.disabled = endInput.disabled = true;
          }
          submitJob.disabled=true; report.textContent='正在提交提取请求…';
          void operation.run(signal=>request(`${endpoint}/${row.id}/actions/submit`, getToken(), signal, ticket, {method:'POST'}), receipt=>{
            if (receipt?.status !== 'accepted' || receipt.business_status !== 'pending' || receipt.integration !== 'existing_command' ||
                !uuid.test(receipt.feedback_id) || receipt.root_feedback_id !== receipt.feedback_id) throw Error();
            feedbackId=receipt.feedback_id; inspect.hidden=false; submitJob.hidden=true;
            if (nextWindow) nextWindow.hidden = false;
            report.textContent='提取请求已收件，尚未确认完成。';
          }, err=>{
            if (err?.status === 409) { report.textContent='此区间已有确认请求，或设置已变化。请重新读取后核对。'; return; }
            if ([401,403,404,422].includes(err?.status)) { report.textContent='当前无法提交此任务，请重新读取并核对授权。'; return; }
            report.textContent='未能确认收件。不会自动重试；如须重试，本页只提交同一请求。';
            submitJob.textContent='手动重试同一请求'; submitJob.disabled=false;
          });
        });
        const inspect = button('刷新提取状态',()=>{
          if (!feedbackId || !writable || operation.busy() || !rows.contains(item)) return;
          const labels={pending:'已收件，尚未确认完成', queued:'已排队', running:'正在提取', retry_wait:'等待服务重试',
            waiting_attribution:'等待归属',blocked:'已受阻',failed:'失败',succeeded:'已完成，可到「活动与笔记」查看结果'};
          void operation.run(signal=>request(`/v1/feedback/${feedbackId}/status`,getToken(),signal), data=>{
            if (data?.feedback_id!==feedbackId || data.integration !== 'existing_command' || !Object.hasOwn(labels,data.status) ||
              (data.status==='pending' ? data.completion_source!==null : data.completion_source!=='extraction_run' || !uuid.test(data.run_id))) throw Error();
            report.textContent='提取状态：'+labels[data.status]+'。';
          },()=>{report.textContent='未能确认最新提取状态。';});
        });
        const nextWindow = !directSavedWindow ? button('选择另一子区间', () => {
          if (!feedbackId || !writable || operation.busy() || !rows.contains(item)) return;
          ticket = undefined; feedbackId = undefined;
          startInput.disabled = endInput.disabled = false;
          inspect.hidden = true; nextWindow.hidden = true;
          submitJob.textContent = defaultSubmitText; submitJob.disabled = false; submitJob.hidden = false;
          report.textContent = ''; startInput.focus();
        }) : undefined;
        inspect.hidden=!feedbackId;
        submitJob.hidden=!!feedbackId;
        if (nextWindow) nextWindow.hidden = !feedbackId;
        if (feedbackId) report.textContent='此区间的提取已收件。可刷新运行状态。';
        else if (ticket) {
          submitJob.textContent='手动核对并恢复原请求';
          report.textContent='此区间有已预留的请求，收件尚未确认。不会自动重试。';
        }
        const scopeLabel = `${act.interval.start} — ${act.interval.end} (UTC)`;
        const activeLabel = ticket ? `${ticket.interval.start} — ${ticket.interval.end} (UTC)` : scopeLabel;
        if (directSavedWindow) {
          item.append(element('p','已保存提取区间：'+activeLabel), submitJob, inspect, report);
        } else {
          const startWrap = element('label','单次提取起点（UTC） '); startWrap.append(startInput);
          const endWrap = element('label',`单次提取终点（UTC，最长 ${maxLabel}） `); endWrap.append(endInput);
          item.append(element('p','已保存授权范围：'+scopeLabel), startWrap, endWrap, submitJob, inspect, nextWindow, report);
        }
      }
      function save(trigger, values) {
        if (!writable || operation.busy() || !rows.contains(item)) return;
        const hadFocus = doc.activeElement === trigger;
        const controls = rowControls();
        const body = {enabled:values ? row.enabled : !row.enabled, expected_revision:row.revision};
        if (values) body.values = values;
        refresh.disabled = true;
        for (const control of controls) control.disabled = true;
        status.textContent = '正在保存…';
        void operation.run(signal => request(`${endpoint}/${row.id}`, adminForm ? adminToken : getToken(), signal, body), data => {
          if (!validDetail(data, row, scope)) throw Error();
          let drafts;
          if (!values && data.has_fields && row.has_fields) {
            drafts = new Map();
            for (const [key, {control, spec, initialText}] of inputs) {
              if (data.fields[key]?.type !== spec.type || data.values[key] !== row.values[key]) continue;
              const read = fieldValue(control, spec, row.values[key], initialText);
              if (read !== row.values[key]) drafts.set(key, spec.type === 'boolean' ? control.checked : control.value);
            }
          }
          const next = renderRow(data, drafts);
          item.replaceWith(next);
          confirmed = confirmed.map(other => other.id === row.id ? data : other);
          for (const control of controls) control.disabled = false;
          refresh.disabled = false;
          status.textContent = !values ? '已保存模块策略。' : data.apply_status === 'host_not_wired'
            ? '已保存模块参数；宿主尚未接入，当前未应用。' : '已保存模块参数。';
          if (hadFocus) next.querySelector(values ? 'button[type="submit"]' : 'button')?.focus({preventScroll:true});
          if (data.enabled !== row.enabled || data.effective_enabled !== row.effective_enabled ||
              data.parameter_repair_required !== row.parameter_repair_required) managedAccess.onModulePolicyChange?.();
        }, error => {
          writable = false;
          failed(error, true);
          if (hadFocus && !refresh.hidden) refresh.focus({preventScroll:true});
        });
      }
      return item;
    }
    function load(candidate) {
      if (operation.busy()) return;
      writable = false; refresh.disabled = true;
      for (const control of rowControls()) control.disabled = true;
      status.textContent = candidate ? '正在验证管理员身份…' : '正在读取…';
      void operation.run(async signal => {
        if (candidate) {
          // These endpoints also accept an ordinary bearer. Verify the role
          // before sending it to the shared path; never fall into account scope.
          const identity = await request('/v1/me', candidate, signal);
          if (signal.aborted) throw Error();
          if (identity?.role !== 'admin') throw {status:403};
        }
        const token = adminForm ? candidate ?? adminToken : getToken();
        if (moduleId) {
          const detail = await request(`${endpoint}/${moduleId}`, token, signal);
          if (!validDetail(detail, {id:moduleId, category:detail?.category}, scope)) throw Error();
          return [detail];
        }
        const data = await request(endpoint, token, signal);
        if (signal.aborted || data?.scope !== scope || !Array.isArray(data.modules) || data.modules.length > 32 ||
            !data.modules.every(row => validRow(row, scope) && typeof row.has_fields === 'boolean') ||
            new Set(data.modules.map(row => row.id)).size !== data.modules.length) throw Error();
        const visible = data.modules.filter(row => !category || panelCategory(row) === category);
        return Promise.all(visible.map(async row => {
          if (!row.has_fields) return row;
          const detail = await request(`${endpoint}/${row.id}`, token, signal);
          if (!validDetail(detail, row, scope)) throw Error();
          return detail;
        }));
      }, modules => {
        draw(modules);
        if (candidate) {
          adminToken = candidate; adminForm.hidden = true; disconnect.hidden = false;
        }
      }, error => {
        if (candidate) clear(errorMessage(error, false), error?.status !== 404);
        else failed(error, false);
      });
    }
    function show() {
      if (adminForm) clear('请使用独立的管理员 API 令牌连接。');
      else load();
    }
    if (adminForm) {
      adminForm.addEventListener('submit', event => {
        event.preventDefault();
        const candidate = adminInput.value; adminInput.value = '';
        if (adminForm.hidden || operation.busy()) return;
        if (candidate.length !== 43 || !tokenFormat.test(candidate)) {
          status.textContent = '请输入 43 位管理员 API 令牌。'; return;
        }
        load(candidate);
      }, {signal:lifetime.signal});
      disconnect.addEventListener('click', show, {signal:lifetime.signal});
    }
    show();
    return {show, hide:() => clear('', false), destroy() {
      clear('', false); lifetime.abort(); slot.remove(); if (help) help.hidden = false;
    }};
  }

  const subjectOK = n => typeof n === 'string' && /^[a-z0-9][a-z0-9_-]{0,31}$/.test(n) && !/[^a-z0-9_-]/.test(n);
  const roleOK = role => role === 'user' || role === 'admin';
  const stateLabel = new Map([['active','启用'], ['disabled','已停用'], ['removed','已永久移除（保留数据）']]);
  const purgeLabel = new Map([['pending','已撤销访问，在线数据待清理'], ['failed','清理未完成，可重试'], ['completed','在线数据已清除（不含备份）']]);
  function accountRecord(row) {
    if (!subjectOK(row?.subject) || !roleOK(row.role) || !stateLabel.has(row.state) || !revisionOK(row.revision)) throw Error();
    const {subject, role, state, revision, purge_state, purge_protected} = row;
    if (purge_state !== undefined && (state !== 'removed' || !purgeLabel.has(purge_state))) throw Error();
    if (purge_protected !== undefined && purge_protected !== true) throw Error();
    return {subject, role, state, revision, purge_state, purge_protected};
  }
  const accountErrors = new Map([
    ['account_subject_reserved', '该标识已使用或已被永久保留。'],
    ['account_recovery_required', '该账号已绑定私有数据，不能在用户管理页重发登录凭据。'],
    ['account_revision_conflict', '修订已变化，未保存。请重新读取账号后再操作。'],
    ['account_state_conflict', '账号状态不允许此操作。请重新读取账号。'],
    ['last_active_admin', '不能移除、停用或降级最后一位仍启用的管理员。'],
    ['account_purge_requires_host', '该账号由外部部署管理，不能在此清除数据。'],
    ['purge_confirmation_required', '请输入完全一致的账号标识以确认删除。'],
    ['account_revision_exhausted', '账号修订已达到上限，未保存。']
  ]);

  function mountManagedAccounts() {
    const form = $('managed-create'), subject = $('managed-subject'), role = $('managed-role');
    const list = $('managed-accounts-list'), status = $('managed-accounts-status'), refresh = $('managed-refresh');
    const issuance = $('managed-issuance'), credential = $('managed-credential');
    const lifetime = new AbortController(), events = {signal:lifetime.signal}, operation = task();
    let accounts = new Map(), active = false, writable = false, issuanceEpoch = 0, purgeEnabled = false;

    function clearIssuance() {
      ++issuanceEpoch;
      credential.value = ''; issuance.hidden = true;
    }
    function lock(locked) {
      writable = !locked;
      for (const control of list.querySelectorAll('button')) control.disabled = locked;
      for (const control of [subject, role, $('managed-create-button')]) control.disabled = locked;
    }
    function draw() {
      list.replaceChildren();
      for (const row of accounts.values()) {
        const item = element('li', undefined, 'policy-row');
        item.dataset.managedSubject = row.subject;
        item.append(element('h3', row.subject), element('p',
          `${row.role === 'admin' ? '管理员' : '普通账号'} · ${purgeLabel.get(row.purge_state) ?? stateLabel.get(row.state)} · 修订 ${row.revision}`));
        if (row.state !== 'removed') {
          const actions = element('div', undefined, 'managed-account-actions');
          const nextRole = row.role === 'admin' ? 'user' : 'admin';
          const add = (action, label, body, state, expectedRole = row.role) => {
            const trigger = button(label, () => {
              if (!active || !writable || operation.busy() || !list.contains(item)) return;
              if (action === 'remove' && !win.confirm(`永久移除「${row.subject}」？令牌将失效，标识将永久保留且不能恢复。此操作保留个人数据，不会删除数据。`)) return;
              change(row.subject, action, {...body, expected_revision:row.revision}, {
                subject:row.subject, role:expectedRole, state, revision:row.revision + 1
              });
            });
            trigger.dataset.accountAction = action;
            trigger.setAttribute('aria-label', `${label}：${row.subject}`);
            actions.append(trigger);
          };
          add('role', nextRole === 'admin' ? '提升为管理员' : '降级为普通账号', {role:nextRole}, row.state, nextRole);
          if (row.state === 'active') add('disable', '停用', {}, 'disabled');
          else add('reenable', '重新启用并签发令牌', {}, 'active');
          if (!purgeEnabled || row.purge_protected) add('remove', '永久移除账号（保留数据）', {}, 'removed');
          item.append(actions);
        }
        if (purgeEnabled && !row.purge_protected && (!row.purge_state || row.purge_state === 'failed')) {
          const label = row.purge_state === 'failed' ? '重试清除在线数据' : '删除用户并清除在线数据';
          const purge = button(label, () => {
            if (!active || !writable || operation.busy() || !list.contains(item)) return;
            const typed = win.prompt(`将永久删除「${row.subject}」的在线数据及专属运行资源，撤销访问；此操作不可撤回。备份不在本次清除范围内。请输入完整账号标识以确认：`);
            if (typed !== row.subject) {
              status.textContent = '未提交删除请求。';
              return;
            }
            change(row.subject, 'purge', {expected_revision:row.revision, confirm_subject:typed}, {
              subject:row.subject, role:row.role, state:'removed', revision:row.revision + 1, purge_state:'pending'
            });
          });
          purge.dataset.accountAction = 'purge'; purge.setAttribute('aria-label', `${label}：${row.subject}`);
          item.append(purge);
        }
        list.append(item);
      }
    }
    function run(work, success, writing) {
      if (!active || operation.busy()) return;
      clearIssuance(); lock(true); refresh.disabled = true;
      const epoch = issuanceEpoch;
      status.textContent = writing ? '正在更新账号…' : '正在读取账号…';
      void operation.run(work, data => {
        success(data, epoch);
      }, error => {
        if ([401, 403, 404].includes(error?.status) || !writing) {
          accounts.clear(); list.replaceChildren(); form.hidden = true;
        }
        status.textContent = accountErrors.get(error?.code) ?? errorMessage(error, writing);
        refresh.disabled = false;
        managedAccess.onFailure?.(error);
      });
    }
    function load() {
      run(signal => request(accountsEndpoint, managedAccess.getToken(), signal), data => {
        if (!Array.isArray(data?.accounts)) throw Error();
        purgeEnabled = data.purge_enabled === true;
        const rows = data.accounts.map(accountRecord);
        const next = new Map(rows.map(row => [row.subject, row]));
        if (next.size !== rows.length) throw Error();
        // Completed purge receipts reserve the subject but are no longer manageable accounts.
        let newlyCleared = false;
        for (const row of rows) {
          if (row.purge_state !== 'completed') continue;
          if (accounts.has(row.subject)) newlyCleared = true;
          next.delete(row.subject);
        }
        accounts = next; draw(); lock(false); form.hidden = false; refresh.disabled = false;
        status.textContent = newlyCleared ? '在线数据已清除（不含备份），已从账号列表移除。' :
          (accounts.size ? '已读取账号。' : '没有可管理的账号。');
      }, false);
    }
    function change(target, action, body, expected) {
      const create = action === 'create', issues = create || action === 'reenable';
      if (!subjectOK(target) || (!create && !revisionOK(body.expected_revision))) return;
      // Only actions selected by this panel reach this exact same-origin route.
      const path = create ? accountsEndpoint : `${accountsEndpoint}/${target}/${action}`;
      run(signal => request(path, managedAccess.getToken(), signal, body, {method:action === 'role' ? 'PUT' : 'POST'}), (data, epoch) => {
        const row = accountRecord(issues ? data?.account : data);
        if (Object.keys(expected).some(key => row[key] !== expected[key])) throw Error();
        const value = issues ? data.credential : null;
        if (issues && (typeof value !== 'string' || value.length !== 43 || !tokenFormat.test(value))) throw Error();
        accounts.set(row.subject, row); draw(); lock(false); refresh.disabled = false;
        if (create) { subject.value = ''; role.value = 'user'; }
        status.textContent = action === 'purge' ? '已提交删除请求；请重新读取账号以核对清理结果。' : '账号已更新。';
        if (issues && epoch === issuanceEpoch && !doc.hidden) {
          credential.value = value; issuance.hidden = false;
          credential.focus({preventScroll:true});
        } else if (issues) {
          status.textContent = '账号已更新；新令牌未显示，无法再次读取。';
        } else {
          managedAccess.onAccountChange?.(row);
        }
      }, true);
    }
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (!active || !writable || operation.busy()) return;
      if (!subjectOK(subject.value) || !roleOK(role.value)) {
        status.textContent = '请输入有效的账号标识和角色。'; return;
      }
      change(subject.value, 'create', {subject:subject.value, role:role.value},
        {subject:subject.value, role:role.value, state:'active', revision:1});
    }, events);
    refresh.addEventListener('click', load, events);
    $('managed-dismiss').addEventListener('click', () => { clearIssuance(); refresh.focus(); }, events);
    doc.addEventListener('visibilitychange', () => { if (doc.hidden) clearIssuance(); }, events);
    function show() { active = true; load(); }
    function hide() {
      active = false; operation.abort(); clearIssuance(); accounts.clear(); list.replaceChildren();
      lock(true); form.hidden = true; subject.value = ''; role.value = 'user';
      refresh.disabled = false; status.textContent = '';
    }
    show();
    return {show, hide, destroy() { hide(); lifetime.abort(); }};
  }

  function mountSystemModel() {
    const form = $('system-model-form'), input = $('system-model-input'), refresh = $('system-model-refresh');
    const status = $('system-model-status'), saved = $('system-model-saved'), displayedRevision = $('system-model-revision');
    const lifetime = new AbortController(), events = {signal:lifetime.signal}, operation = task();
    const personal = $('system-model-personal');
    personal.addEventListener('click', event => {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (active && accountModel && !personal.hidden) navigate('model-gateway');
    }, events);
    const maximum = 9223372036854775807n;
    let active = false, revision = null;
    function clear() {
      personal.hidden = true; revision = null; input.value = saved.textContent = displayedRevision.textContent = ''; form.hidden = true;
    }
    function load(model) {
      if (!active || operation.busy()) return;
      const writing = model !== undefined, previous = revision;
      // ModelSelection uses a signed 63-bit positive integer, unlike account CAS.
      // Read and send its decimal digits verbatim, never a rounded JS Number.
      const body = writing ? `{"model":${JSON.stringify(model)},"revision":${previous}}` : undefined;
      clear(); refresh.hidden = false; refresh.disabled = true;
      status.textContent = writing ? '正在保存系统模型…' : '正在读取系统模型…';
      void operation.run(signal => request(systemEndpoint + '/model', managedAccess.getToken(), signal, body, {raw:true}), text => {
        if (text.length > 4096) throw Error();
        const data = JSON.parse(text);
        if (!writing && data?.mode === 'account' && Object.keys(data).length === 1) {
          status.textContent = '此部署使用按账号独立的模型网关，没有可修改的共享默认模型。' +
            (accountModel ? '请到个人模型网关配置自己的模型。' : '当前账号尚未接通个人模型设置。');
          personal.hidden = !accountModel; refresh.disabled = false; return;
        }
        const digits = [...text.matchAll(/"revision"\s*:\s*([1-9][0-9]{0,18})(?=\s*[,}])/g)];
        const exact = digits[0]?.[1];
        if (!data || Object.keys(data).length !== 2 || !modelID(data.model) || typeof data.revision !== 'number' ||
            digits.length !== 1 || BigInt(exact) > maximum ||
            (writing && (data.model !== model || BigInt(exact) !== BigInt(previous) + 1n))) throw Error();
        revision = exact; saved.textContent = input.value = data.model; displayedRevision.textContent = revision;
        form.hidden = false; form.querySelector('button').disabled = BigInt(revision) === maximum; refresh.disabled = false;
        status.textContent = writing ? '已保存系统模型。' : BigInt(revision) === maximum ? '修订已达到上限，无法保存。' : '已读取系统模型设置。';
      }, error => {
        status.textContent = errorMessage(error, writing, true);
        refresh.hidden = [401, 403, 404].includes(error?.status); refresh.disabled = false;
        managedAccess.onFailure?.(error);
      });
    }
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (revision === null || BigInt(revision) === maximum) return;
      if (!modelID(input.value)) { status.textContent = '请输入有效的模型标识，不要输入供应商地址。'; return; }
      load(input.value);
    }, events);
    refresh.addEventListener('click', () => load(), events);
    function show() { active = true; load(); }
    function hide() {
      active = false; operation.abort(); clear(); refresh.hidden = false; refresh.disabled = false; status.textContent = '';
    }
    show();
    return {show, hide, destroy() { hide(); lifetime.abort(); }};
  }

  function approvedURL(value) {
    if (typeof value !== 'string' || value.length > 2048 || !/^https:\/\/[a-z0-9.-]+(?::[1-9][0-9]{0,4})?(?:\/[A-Za-z0-9._~-]+)*$/.test(value) || /\s/.test(value)) return false;
    try {
      const url = new URL(value);
      const labels = url.hostname.split('.');
      return labels.length >= 2 && url.hostname.length <= 253 && /^[a-z]/.test(labels.at(-1)) &&
        labels.every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label)) &&
        (url.href === value || url.href === value + '/');
    } catch (_) { return false; }
  }

  function mountModelPolicy() {
    const endpoint = '/v1/settings/model-policy';
    const form = $('model-policy-form'), mode = $('model-policy-mode'), bases = $('model-policy-bases');
    const refresh = $('model-policy-refresh'), status = $('model-policy-status');
    const lifetime = new AbortController(), events = {signal:lifetime.signal}, operation = task();
    let saved = null, visible = false;
    function validBases(list) {
      return Array.isArray(list) && list.length <= 32 && list.every(approvedURL) && new Set(list).size === list.length;
    }
    function checked(data, body) {
      if (!isRecord(data) || Object.keys(data).length !== 3 || typeof data.revision !== 'string' ||
          !/^[a-f0-9]{64}$/.test(data.revision) || typeof data.allow_public_https !== 'boolean' ||
          !validBases(data.approved_base_urls)) throw Error();
      if (body && (data.allow_public_https !== body.allow_public_https ||
          data.approved_base_urls.length !== body.approved_base_urls.length ||
          !body.approved_base_urls.every(url => data.approved_base_urls.includes(url)))) throw Error();
      return data;
    }
    function describe() {
      const off = mode.value === 'off';
      bases.disabled = off;
      $('model-policy-addresses').hidden = off && !bases.value;
      $('model-policy-help').textContent = off
        ? (bases.value ? '保存关闭策略会清空下列批准列表。切换回其他模式可继续编辑。' : '所有账号都不能通过个人网关访问外部模型。')
        : mode.value === 'list' ? '用户只能从下列地址中选择。请至少填写一个基址。'
        : '除下列可选的批准地址外，用户还可以自行填写公网 HTTPS 基址。';
    }
    function clear() {
      saved = null; form.hidden = true; bases.value = ''; mode.value = 'off'; bases.removeAttribute('aria-invalid');
      $('model-policy-help').textContent = '';
    }
    function load(body) {
      if (!visible || operation.busy()) return;
      const token = managedAccess.getToken(), writing = !!body;
      clear(); refresh.hidden = false; refresh.disabled = true;
      status.textContent = writing ? '正在保存站点策略…' : '正在读取站点策略…';
      let notice = '';
      void operation.run(async signal => {
        try {
          return checked(await request(endpoint, token, signal, body), body);
        } catch (error) {
          // Never replay a write. A lost response may mean it already took effect.
          if (!writing || signal.aborted || [401,403,404].includes(error?.status)) throw error;
          notice = error?.status === 409 ? '策略已被其他管理员修改，本次未保存。'
            : error?.status === 422 ? '策略不符合要求，本次未保存。' : '无法确认本次保存结果。';
          return checked(await request(endpoint, token, signal));
        }
      }, data => {
        saved = data;
        mode.value = data.allow_public_https ? 'public' : data.approved_base_urls.length ? 'list' : 'off';
        bases.value = data.approved_base_urls.join('\n'); describe();
        form.hidden = false; refresh.disabled = false;
        status.textContent = notice ? notice + '已重新读取当前策略，请核对后再修改。'
          : writing ? '站点策略已保存并立即生效。' : '已读取当前站点策略。';
      }, error => {
        status.textContent = error?.status === 404 ? '当前部署不支持在线管理模型访问策略。'
          : notice + errorMessage(error, writing && !notice, true);
        refresh.hidden = [401,403,404].includes(error?.status); refresh.disabled = false;
        managedAccess.onFailure?.(error);
      });
    }
    function edited() {
      if (!saved) return;
      bases.removeAttribute('aria-invalid'); status.textContent = '正在编辑，尚未保存。';
    }
    mode.addEventListener('change', () => { describe(); edited(); }, events);
    bases.addEventListener('input', edited, events);
    refresh.addEventListener('click', () => load(), events);
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (!visible || !saved || operation.busy() || !['off','list','public'].includes(mode.value)) return;
      const off = mode.value === 'off', allow = mode.value === 'public';
      const list = off ? [] : bases.value.split(/\r?\n/).filter(Boolean);
      if ((!allow && !off && !list.length) || !validBases(list)) {
        status.textContent = '请检查批准列表：仅限列表模式至少填写一个地址，每行一个规范的 HTTPS 基址，最多 32 个，不能重复。';
        bases.setAttribute('aria-invalid','true'); bases.focus(); return;
      }
      const scope = off ? '关闭所有账号的外部模型访问并清空批准列表' : allow
        ? `允许所有账号自选公网 HTTPS 服务，另明确批准 ${list.length} 个地址` : `仅允许访问 ${list.length} 个明确批准的地址`;
      const risk = list.length ? '明确批准的地址可以访问内网。' : '';
      if (!win.confirm(`确认${scope}？${risk}保存后立即生效。`)) return;
      load({expected_revision:saved.revision, approved_base_urls:list, allow_public_https:allow});
    }, events);
    function show() { visible = true; load(); }
    function hide() { visible = false; operation.abort(); clear(); refresh.hidden = true; status.textContent = ''; }
    show();
    return {show, hide, destroy() { hide(); lifetime.abort(); }};
  }

  function mountAccountModel(getToken) {
    const $ = key => doc.getElementById('account-model-' + key);
    const form = $('form'), base = $('base'), model = $('name'), key = $('key'), replace = $('replace');
    const publicBase = $('public-base'), baseOptions = $('base-options');
    const refresh = $('refresh'), status = $('status'), clearSaved = $('clear-saved');
    const lifetime = new AbortController(), events = {signal:lifetime.signal}, operation = task();
    let profile = null, needsRefresh = false;
    const validKey = value => /^[A-Za-z0-9._~+/-]{1,8192}={0,2}$/.test(value) && !/[^A-Za-z0-9._~+/=-]/.test(value);
    const addressField = () => profile?.allow_public_https ? publicBase : base;
    const canConfigure = data => data.allow_public_https || data.approved_base_urls.length > 0;
    function allowedURL(data, value) {
      return data.approved_base_urls.includes(value) || (data.allow_public_https && approvedURL(value));
    }
    function clear() {
      profile = null; needsRefresh = false; form.hidden = clearSaved.hidden = true;
      base.replaceChildren(); baseOptions.replaceChildren(); publicBase.value = model.value = key.value = '';
      $('public-fields').hidden = publicBase.disabled = true;
      replace.checked = false;
      $('replace-label').hidden = $('key-fields').hidden = true;
      $('summary').textContent = $('key-help').textContent = '';
    }
    function needsKey() {
      return profile && (!profile.configured || profile.base_url !== addressField().value);
    }
    function keyFields() {
      const enabled = profile && canConfigure(profile);
      const required = enabled && needsKey();
      $('replace-label').hidden = !enabled || !!required;
      key.required = !!(required || replace.checked);
      key.disabled = needsRefresh || !key.required;
      $('key-fields').hidden = !key.required;
      $('key-help').textContent = required ? '首次配置或更换地址时必须提供新密钥。' : '保存后，新密钥将替换已保存的密钥。';
      if (!key.required) key.value = '';
    }
    function readProfile(data) {
      if (!data || !revisionOK(data.revision) || typeof data.configured !== 'boolean' ||
          typeof data.has_api_key !== 'boolean' || !Array.isArray(data.approved_base_urls) ||
          (data.allow_public_https !== undefined && typeof data.allow_public_https !== 'boolean') ||
          data.approved_base_urls.length > 32 ||
          !data.approved_base_urls.every(approvedURL) ||
          (data.configured ? !data.has_api_key || !allowedURL(data,data.base_url) || !modelID(data.model)
            : data.base_url !== null || data.model !== null)) throw Error();
      const {revision, configured, base_url, model, has_api_key, approved_base_urls} = data;
      return {revision, configured, base_url, model, has_api_key, approved_base_urls, allow_public_https:data.allow_public_https === true};
    }
    function draw(data, locked = false) {
      profile = data; needsRefresh = locked;
      const enabled = canConfigure(data), custom = data.allow_public_https;
      for (const control of [model, replace, $('clear'), $('save')]) control.disabled = locked || !enabled;
      clearSaved.disabled = locked;
      $('approved-fields').hidden = custom; base.disabled = custom || locked || !enabled;
      $('public-fields').hidden = !custom; publicBase.disabled = !custom || locked; publicBase.required = custom;
      clearSaved.hidden = !data.has_api_key;
      const placeholder = element('option', '请选择已批准的 URL');
      placeholder.value = ''; placeholder.disabled = true;
      base.replaceChildren(placeholder);
      baseOptions.replaceChildren();
      for (const value of new Set(data.approved_base_urls)) {
        const option = element('option', value); option.value = value; (custom ? baseOptions : base).append(option);
      }
      addressField().value = data.base_url ?? '';
      model.value = data.model ?? '';
      $('summary').textContent = !enabled ? '此部署已关闭模型出口，不能保存新的个人网关配置。' : data.configured ? '已保存个人网关和密钥（未测试连接）。' : data.has_api_key
        ? '已保存的配置不可用。请选择允许的 URL，并填写新密钥。' : '尚未配置个人网关。';
      keyFields(); form.hidden = false;
    }
    function load(body) {
      if (operation.busy()) return;
      const confirmed = profile, writing = body !== undefined, clearing = body?.clear === true;
      const returnFocus = clearing && doc.activeElement === clearSaved;
      clear(); refresh.hidden = false; refresh.disabled = true;
      status.textContent = clearing ? '正在清除…' : writing ? '正在保存…' : '正在读取…';
      void operation.run(signal => {
        const pending = request(modelEndpoint, getToken(), signal, body);
        body = undefined;
        return pending;
      }, data => {
        const next = readProfile(data);
        if (clearing && (next.configured || next.has_api_key || next.revision <= confirmed.revision)) throw Error();
        draw(next); refresh.disabled = false;
        status.textContent = clearing ? '已清除保存的 API 密钥和个人网关配置。' : writing ? '已保存个人网关设置。' : '已读取个人网关设置。';
        if (returnFocus) (canConfigure(next) ? addressField() : refresh).focus({preventScroll:true});
      }, error => {
        const keep = confirmed && uncertain(error);
        if (keep) draw(confirmed, true);
        status.textContent = errorMessage(error, writing) + (keep ? ' 当前显示上次确认的配置。' : '');
        refresh.hidden = [401, 403, 404].includes(error?.status); refresh.disabled = false;
        if (returnFocus && !refresh.hidden) refresh.focus({preventScroll:true});
      });
    }
    function changeAddress() {
      // A draft credential belongs to the previous destination even before first save.
      key.value = ''; replace.checked = false; keyFields();
    }
    base.addEventListener('change', changeAddress, events);
    publicBase.addEventListener('input', changeAddress, events);
    replace.addEventListener('change', keyFields, events);
    $('clear').addEventListener('click', () => { key.value = ''; key.focus(); }, events);
    refresh.addEventListener('click', () => load(), events);
    clearSaved.addEventListener('click', () => {
      if (!profile?.has_api_key || needsRefresh || operation.busy() || form.hidden) return;
      if (!win.confirm('清除已保存的 API 密钥和个人网关配置？重新配置前，新的个人网关请求将不可用。此操作不会撤销供应商处的密钥。')) return;
      load({clear:true, expected_revision:profile.revision});
    }, events);
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (!profile || needsRefresh || operation.busy() || form.hidden) return;
      if (!canConfigure(profile)) return;
      const value = addressField().value;
      if (!allowedURL(profile,value) || !modelID(model.value)) {
        status.textContent = profile.allow_public_https ? '请填写规范的 HTTPS 基址和有效的模型标识。' : '请选择已批准的 URL，并输入有效的模型标识。'; return;
      }
      const body = {expected_revision:profile.revision, base_url:value, model:model.value};
      if (needsKey() || replace.checked) {
        if (!validKey(key.value)) { status.textContent = '请输入有效的新 API 密钥。'; return; }
        body.api_key = key.value;
      }
      load(body);
    }, events);
    function hide() {
      operation.abort(); clear(); refresh.hidden = true; refresh.disabled = false; status.textContent = '';
    }
    load();
    return {show:() => load(), hide, destroy() { hide(); lifetime.abort(); }};
  }

  return {
    show(id, query, {account = false, modules = false, formal: formalMode = false, token = null,
      accountModuleControls = false, accountModelSettings = false, managed = false, managedAdmin = false,
      personalLaneUnavailable = false} = {}) {
      formal = formalMode;
      managedMode = formal && managed;
      accountModules = formal && !!token && !personalLaneUnavailable && accountModuleControls;
      accountModel = formal && !!token && !personalLaneUnavailable && accountModelSettings;
      localVisible.clear();
      if (account && localControllers.account && localLinks.has('account') && panels.has('account')) {
        localVisible.add('account');
        if (modules && localControllers['user-modules'] && localLinks.has('user-modules') && panels.has('user-modules')) {
          localVisible.add('user-modules');
        }
      }
      if (personalNav && localVisible.has('account')) {
        personalNav.hidden = false;
        if (personalNav.parentNode !== nav) nav.prepend(personalNav);
      } else personalNav?.remove();
      if (moduleNav) moduleNav.hidden = !localVisible.has('user-modules');
      const deviceLink = localLinks.get('my-devices');
      if (deviceLink) {
        const visible = managedMode && !!token && localVisible.has('account');
        deviceLink.parentElement.hidden = !visible;
        if (visible && panels.has('my-devices')) localVisible.add('my-devices');
      }
      for (const id of [accountsId, systemModelId, modelPolicyId, 'device-exchange']) {
        const anchor = localLinks.get(id);
        if (anchor) anchor.parentElement.hidden = !managedAdmin;
        if (managedMode && managedAdmin && anchor && panels.has(id)) localVisible.add(id);
      }
      if ((managedMode ? managedAdmin : accountModules) && localLinks.has(globalId) && panels.has(globalId)) {
        localVisible.add(globalId);
      }
      if (operatorNav && localVisible.has(globalId)) {
        operatorNav.hidden = false;
        if (operatorNav.parentNode !== nav) nav.append(operatorNav);
      } else operatorNav?.remove();
      // An old bookmark remains valid; new links always use the generic module ID.
      if (id === 'recording-system-settings') id = systemItem('recording_upload');
      if (id === 'extraction-modules') id = 'application-modules';
      active = true; selected = id === 'module-center' ? 'preprocessing-modules' : id; search = query;
      if (managedMode && managedAdmin && systemNav) {
        for (const key of systemLinks.keys()) localVisible.add(key);
        const moduleId = selected?.startsWith(systemPrefix) ? selected.slice(systemPrefix.length) : '';
        if (/^[a-z][a-z0-9_]{0,54}$/.test(moduleId) && !/[^a-z0-9_]/.test(moduleId)) ensureSystemItem(moduleId);
        discoverSystemItems();
      }
      if (personalLaneUnavailable) { loaded = true; progress.hidden = true; }
      visible(true); paint();
      if (!personalLaneUnavailable) void load(token);
    },
    hide,
    reset() {
      pending?.abort(); pending = null;
      loaded = false; selected = null; search = ''; coreDefault = undefined;
      hide();
      for (const controller of controllers.values()) controller?.destroy?.();
      controllers.clear();
      mountModule?.reset(); mountModule = null;
      for (const section of sections) section.remove();
      sections.clear(); links.clear();
      for (const key of dynamicPanels) {
        panels.get(key).remove(); panels.delete(key);
        if (key !== 'collection-modules') mounts.delete(key);
      }
      dynamicPanels.clear(); directoryLoaded = false;
      for (const [id, entry] of systemLinks) {
        entry.cell.remove(); panels.get(id).remove(); panels.delete(id); localLinks.delete(id); mounts.delete(id);
      }
      systemLinks.clear();
      if (systemStatus) { systemStatus.hidden = true; systemStatus.textContent = ''; }
      for (const panel of panels.values()) panel.hidden = true;
      progress.hidden = true; progress.textContent = '';
      $('results-settings-empty').hidden = true;
    }
  };
});
