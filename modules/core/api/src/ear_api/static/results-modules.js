/* Results host for trusted, installed Web assets. This is not a script sandbox. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory(require('./module-ui.js'));
  else root.EarResultsModules = factory(root.EarModuleUI);
})(typeof window !== 'undefined' ? window : globalThis, function (ui) {
  'use strict';
  const root = '/results/';
  const moduleId = value => typeof value === 'string' && /^[a-z][a-z0-9_]{0,54}$/.test(value);
  const viewId = value => typeof value === 'string' && /^[a-z][a-z0-9-]{0,54}$/.test(value);
  const assetName = value => typeof value === 'string' && /^[a-z][a-z0-9_-]{0,54}\.(?:js|css)$/.test(value);
  const validBundle = assets => Array.isArray(assets) && assets.length <= 8 && assets.every(assetName) &&
    new Set(assets).size === assets.length && assets.some(name => name.endsWith('.js'));
  const validLabel = label => typeof label === 'string' && label.length <= 80 && !!label.trim() && [...label].length <= 40;
  const localPath = value => typeof value === 'string' && /^\/[a-z][a-z0-9-]{0,54}\/$/.test(value);
  const registries = new WeakMap();
  const defaultIcon = `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7">
    <rect x="4" y="4" width="16" height="16" rx="3"/><path d="M8 9h8m-8 6h8"/>
  </svg>`;

  // Shell-owned markup selected by token before any module bundle loads.
  const railIcons = new Map([
    ['calendar', `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7">
    <rect x="4" y="5" width="16" height="16" rx="3"/><path d="M8 3v4m8-4v4M4 10h16M8 14h8m-8 3h5"/>
  </svg>`],
    ['sequence', `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7">
    <path d="M6 7.5v9m6-10h8m-8 5.5h6m-6 5.5h8"/><circle cx="6" cy="5.5" r="2"/><circle cx="6" cy="18.5" r="2"/>
  </svg>`],
    ['pin', `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
    <path d="M20 10c0 5-8 11-8 11S4 15 4 10a8 8 0 1 1 16 0Z"/><circle cx="12" cy="10" r="2.8"/>
  </svg>`],
    ['microphone', `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
    <rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 10v2a7 7 0 0 0 14 0v-2M12 19v3m-3 0h6"/>
  </svg>`],
  ]);

  function installedViews(data) {
    const rows = data?.modules;
    if (!Array.isArray(rows) || rows.length > 32) throw Error('Invalid module directory');
    const ids = new Map(), keys = new Map(), views = new Map();
    const count = (map, key) => map.set(key, (map.get(key) || 0) + 1);
    for (const row of rows) {
      if (moduleId(row?.id)) count(ids, row.id);
      if (viewId(row?.frontend?.view_id)) count(keys, row.frontend.view_id);
    }
    for (const row of rows) {
      const {view_id:key, label, assets, rail_icon:railIcon} = row?.frontend || {};
      const id = row?.id;
      if (ids.get(id) !== 1 || keys.get(key) !== 1 || row.installed === false ||
          !validLabel(label) || !validBundle(assets)) continue;
      views.set(key, {id, key, label, assets:[...assets], home:row.frontend.home === true,
        ...(id === 'recording_upload' && row.manual_extract_available === false
          ? {manualExtractAvailable:false} : {}),
        ...(id === 'recording_upload' && row.manual_extract_max_seconds !== undefined
          ? {manualWindowSeconds:ui.manualWindowSeconds(row.manual_extract_max_seconds)} : {}),
        ...(row.query_namespace === true ? {queryNamespace:true,
          ...(Array.isArray(row.ui_capabilities) ? {uiCapabilities:[...row.ui_capabilities]} : {})} : {}),
         ...(row.system_settings === true ? {systemSettings:true} : {}),
        ...(railIcons.has(railIcon) ? {railIcon} : {}),
        path:localPath(row.frontend.path) ? row.frontend.path : null});
    }
    return views;
  }

  function settingsView(item) {
    const {id:key, module_id:id, label, assets} = item || {};
    if (!moduleId(id) || key !== `settings-${id}` || !validLabel(label) || !validBundle(assets)) return null;
    return {id, key, label, assets:[...assets]};
  }

  function homeView(views) {
    const homes = [...views.values()].filter(view => view.home);
    return homes.length === 1 ? homes[0] : null;
  }

  function parseRoute(search) {
    const q = new URLSearchParams(search);
    const modes = q.getAll('view'), items = q.getAll('item');
    q.delete('view'); q.delete('item');
    if (!modes.length) return {kind:'home', key:null, query:q};
    if (modes.length === 1 && modes[0] === 'settings') {
      return {kind:'settings', key:items.length === 1 ? items[0] : null, query:q};
    }
    const key = modes.length === 1 && modes[0] === 'module' && items.length === 1 && viewId(items[0]) ? items[0] : null;
    return {kind:'module', key, query:q};
  }
  function queryHref(view, home, query) {
    const extra = new URLSearchParams(query), q = new URLSearchParams();
    if (view !== home) { q.set('view','module'); q.set('item',view.key); }
    for (const [key,value] of extra) if (key !== 'view' && key !== 'item') q.append(key,value);
    return root + (q.size ? '?' + q : '');
  }
  // Receipt helpers are a compatibility layer for existing upload adapters.
  function receiptParams(receipt) {
    return ui.isId(receipt) ? new URLSearchParams({receipt}) : new URLSearchParams();
  }
  function moduleHref(key, receipt) {
    return viewId(key) ? queryHref({key},null,receiptParams(receipt)) : root;
  }
  function publicGet(win, path, signal, token = null) {
    return ui.scopedRequest(win, (method, target) => method === 'GET' &&
      (target === '/v1/session' || target === '/v1/web-views'), () => token)(path,signal);
  }

  function registrationScope(win) {
    if (registries.has(win)) return registries.get(win);
    const doc = win.document, activeScripts = new WeakMap();
    // Business and settings loaders share current-script validation, not caches or privileges.
    win.EarWebModules = Object.freeze({register(key, adapter) {
      // Only a synchronous registration from a script the host is currently loading counts.
      const script = doc.currentScript;
      const entry = script && activeScripts.get(script);
      if (!entry) throw Error('Unexpected module registration');
      if (entry.invalid || entry.adapter || entry.key !== key || typeof adapter?.mount !== 'function' ||
          (adapter.allows !== undefined && typeof adapter.allows !== 'function')) {
        entry.invalid = true;
        throw Error('Invalid module registration');
      }
      entry.adapter = adapter;
    }});
    registries.set(win, activeScripts);
    return activeScripts;
  }

  function assetLoader(win) {
    const doc = win.document, activeScripts = registrationScope(win);
    const cache = new Map();
    function appendAsset(view, name, entry) {
      const isScript = name.endsWith('.js');
      const element = doc.createElement(isScript ? 'script' : 'link');
      const url = new URL(root + `module-assets/${view.id}/${name}`, win.location.origin).href;
      if (isScript) {
        // Sequential awaits order this bundle without blocking a different bundle's scripts.
        element.async = true; element.src = url;
        activeScripts.set(element,entry);
      } else {
        element.rel = 'stylesheet'; element.href = url;
        element.media = 'not all'; // Do not apply module CSS outside its selected view.
        entry.styles.push(element);
      }
      const {signal} = entry.controller;
      return new Promise((resolve, reject) => {
        function finish(ok) {
          win.clearTimeout(timer);
          element.onload = element.onerror = null;
          signal.removeEventListener('abort', fail);
          if (isScript) activeScripts.delete(element);
          if (isScript || !ok) element.remove();
          if (ok) resolve();
          else reject(Error('Module asset unavailable'));
        }
        const fail = () => finish(false);
        const timer = win.setTimeout(fail,10000);
        element.onload = () => finish(true);
        element.onerror = fail;
        signal.addEventListener('abort',fail,{once:true});
        if (signal.aborted) fail();
        else doc.head.append(element);
      });
    }
    function load(view) {
      if (cache.has(view)) return cache.get(view).promise;
      const entry = {key:view.key, controller:new win.AbortController(), styles:[], adapter:null, invalid:false};
      cache.set(view,entry);
      entry.promise = (async () => {
        try {
          // The manifest declares order, including dependencies before the registering script.
          for (const name of view.assets) {
            await appendAsset(view,name,entry);
            if (entry.invalid) throw Error('Invalid module registration');
          }
          if (!entry.adapter) throw Error('Missing module adapter');
          return entry;
        } catch (error) {
          for (const style of entry.styles) style.remove();
          throw error;
        }
      })();
      return entry.promise;
    }
    function reset() {
      for (const entry of cache.values()) {
        entry.controller.abort();
        for (const style of entry.styles) style.remove();
      }
      cache.clear();
    }
    return {load, reset};
  }

  function settingsHost(win) {
    const assets = assetLoader(win);
    const doc = win.document;
    function mount(view, panel) {
      let controller, activeStyles = [];
      function hide() {
        controller?.abort(); controller = null;
        for (const style of activeStyles) style.media = 'not all';
        activeStyles = [];
        panel.replaceChildren();
      }
      async function show() {
        hide();
        const {signal} = (controller = new win.AbortController());
        const status = doc.createElement('p');
        status.className = 'subtle'; status.setAttribute('role', 'status');
        status.textContent = '正在加载模块设置…'; panel.append(status);
        try {
          const {adapter, styles} = await assets.load(view);
          if (signal.aborted) return;
          activeStyles = styles;
          for (const style of styles) style.media = 'all';
          const container = doc.createElement('div'); panel.append(container);
          // Trusted DOM code, not a sandbox. There is no host request, auth,
          // config snapshot or runtime control in the settings adapter contract.
          await adapter.mount(Object.freeze({container, signal}));
          if (!signal.aborted) status.remove();
        } catch (_) {
          if (signal.aborted) return;
          hide();
          status.textContent = '无法加载此模块的设置。请刷新页面后重试。'; panel.append(status);
        }
      }
      void show();
      return {show, hide};
    }
    return {mount, reset:assets.reset};
  }

  function boot(win, {sidebar, reader, viewport, beforeTab, footer, el, link, button, navigate, moduleSettingsLink, openSidebar,
    collapseSidebar, getToken, authFailure}) {
    const tabs = new Map(), assets = assetLoader(win), standalone = [];
    let selected = null, controller, activeStyles = [];
    function select(key, href) {
      selected = key;
      for (const [id, tab] of tabs) {
        if (id === key) {
          tab.setAttribute('aria-current','page');
          if (href) tab.href = href;
        } else tab.removeAttribute('aria-current');
      }
    }
    function paint(views) {
      for (const tab of tabs.values()) tab.remove();
      for (const anchor of standalone.splice(0)) anchor.remove();
      tabs.clear();
      const home = homeView(views);
      for (const [key, view] of views) {
        const tab = link('',queryHref(view,home),'rail-icon',() => {
          if (selected === key) openSidebar();
          else navigate(tab.getAttribute('href'));
        });
        tab.dataset.moduleView = key;
        tab.title = view.label;
        tab.setAttribute('aria-controls','week-sidebar'); tab.setAttribute('aria-label',view.label);
        tab.innerHTML = railIcons.get(view.railIcon) || defaultIcon;
        beforeTab.before(tab); tabs.set(key,tab);
        if (view.path) {
          const anchor = link(view.label + '（独立页面）',view.path);
          const arrow = el('span',null,'↗'); arrow.setAttribute('aria-hidden','true');
          anchor.append(' ',arrow); footer.append(anchor); standalone.push(anchor);
        }
      }
      select(selected);
    }
    function hide() {
      controller?.abort(); controller = null;
      for (const style of activeStyles) style.media = 'not all';
      activeStyles = [];
      for (const slot of [sidebar,reader]) { slot.hidden = true; slot.replaceChildren(); }
    }
    function status(text, title = '结果浏览') {
      hide(); reader.hidden = false;
      const heading = el('h2',null,title); heading.id = 'results-module-heading';
      const message = el('p','subtle',text); message.id = 'module-status'; message.setAttribute('role','status');
      reader.append(heading,message);
    }
    async function show(view, home, query, session, notice) {
      status('正在加载此模块…',view.label);
      const {signal} = (controller = new win.AbortController());
      try {
        const {adapter, styles} = await assets.load(view);
        if (signal.aborted) return;
        activeStyles = styles;
        for (const style of styles) style.media = 'all';
        sidebar.hidden = false; reader.replaceChildren();
        const send = ui.scopedRequest(win,adapter.allows || (() => false),() => {
          if (signal.aborted) throw {status:401};
          return getToken();
        },authFailure,view.queryNamespace ? view.id : null,view.uiCapabilities);
        const request = async (path, requestedSignal = signal, options) => {
          const active = requestedSignal === signal ? signal : win.AbortSignal.any([signal,requestedSignal]);
          active.throwIfAborted();
          const data = await send(path,active,options);
          active.throwIfAborted();
          return data;
        };
        const hrefQuery = params => queryHref(view,home,params);
        const navigateQuery = (params, options) => { if (!signal.aborted) navigate(hrefQuery(params),options); };
        const receipts = query.getAll('receipt');
        const receipt = receipts.length === 1 && ui.isId(receipts[0]) ? receipts[0] : null;
        const route = {query:new URLSearchParams(query), receipt, invalidReceipt:receipts.length > 0 && receipt === null};
        const settingsLink = moduleSettingsLink?.(view);
        await adapter.mount(Object.freeze({win, sidebar, reader, viewport, session, route, signal, el, link, button,
          manualExtractAvailable:view.manualExtractAvailable, manualWindowSeconds:view.manualWindowSeconds, settingsLink, hrefQuery, navigateQuery, collapseSidebar:() => { if (!signal.aborted) collapseSidebar(); }, request,
          notice, href:receipt => hrefQuery(receiptParams(receipt)),
          navigate:(receipt,msg) => navigateQuery(receiptParams(receipt),{notice:msg})}));
        if (!signal.aborted && settingsLink && !settingsLink.isConnected) reader.append(settingsLink);
      } catch (_) {
        if (!signal.aborted) status('无法加载此内置页面。',view.label);
      }
    }
    return {paint,select,show,hide,status,reset() { hide(); assets.reset(); select(null); paint(new Map()); },
      discover:async (signal, token) => installedViews(await publicGet(win,'/v1/web-views',signal,token))};
  }
  return {installedViews, homeView, parseRoute, queryHref, moduleHref, publicGet, settingsView, settingsHost, boot};
});
