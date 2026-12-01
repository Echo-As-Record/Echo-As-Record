/* Ear Web shell: connection, settings, and installed view navigation. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) {
    module.exports = factory(require('./results-modules.js'),require('./results-user-modules.js').mount);
  } else factory(root.EarResultsModules,root.EarUserModules).boot(root);
})(typeof window !== 'undefined' ? window : globalThis, function (modules, mountPersonal) {
  'use strict';
  const ROOT = '/results/';
  const PERSONAL = ROOT + '?view=user-modules';
  const TOKEN = /^[A-Za-z0-9_-]{43}$/;
  const plainClick = e => !e.button && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey && !e.defaultPrevented;
  const tokenPrompt = '输入 API 令牌以继续。令牌只在当前页面内存中保留。';
  const previewPrompt = '多用户预览 · 仅含合成数据。请输入账号的访问令牌。';

  function boot(win) {
    const doc = win.document, $ = id => doc.getElementById(id);
    const board = $('board'), viewport = $('reader'), pane = $('reader-pane'), panel = $('week-sidebar');
    const settingsLink = $('settings-link'), toggle = $('sidebar-toggle');
    const personalLink = $('user-modules-link');
    const narrow = win.matchMedia('(max-width: 720px)');
    let wideSidebar = true, narrowSidebar = false;
    let session = null, token = null, connected = false, inSettings = false, inPersonal = false;
    let connecting, discovery, stamp = 0, account = null;
    let baseSession = null;
    const isPreview = () => baseSession?.multiuser_preview === true;
    const previewGet = (value, signal, path) => win.EarModuleUI.scopedRequest(win,
      (method, target) => method === 'GET' && ['/v1/me', '/v1/session'].includes(target),
      () => value)(path, signal);
    const canUsePersonal = () => isPreview() && connected && account !== null && session?.user_modules === true;
    const personal = mountPersonal(win, $('user-modules-content'), () => {
      if (!canUsePersonal() || !inPersonal || !TOKEN.test(token ?? '')) throw {status:401};
      return token;
    }, () => disconnect('访问令牌已失效，请重新连接预览账号。'));
    const isOpen = () => !inPersonal && (narrow.matches ? narrowSidebar : wideSidebar);

    function syncSidebar() {
      const open = isOpen(), obstructed = narrow.matches && open;
      if ((!open && panel.contains(doc.activeElement)) || (obstructed && pane.contains(doc.activeElement))) {
        (inPersonal ? viewport : toggle).focus({preventScroll:true});
      }
      toggle.hidden = inPersonal;
      panel.inert = !open; pane.inert = obstructed;
      board.classList.toggle('sidebar-collapsed', !open);
      const label = open ? '隐藏侧边栏' : '显示侧边栏';
      toggle.setAttribute('aria-expanded', String(open));
      toggle.setAttribute('aria-label', label); toggle.title = label;
    }
    function setSidebar(open) {
      if (narrow.matches) narrowSidebar = open;
      else wideSidebar = open;
      syncSidebar();
    }
    function el(tag, cls, text) {
      const node = doc.createElement(tag);
      if (cls) node.className = cls;
      if (typeof text === 'string') node.textContent = text;
      return node;
    }
    function link(text, href, cls, callback) {
      const a = el('a', cls, text); a.href = href;
      if (callback) a.addEventListener('click', e => {
        if (!plainClick(e)) return;
        e.preventDefault(); callback();
      });
      return a;
    }
    function button(text, fn, cls) {
      const b = el('button', cls, text); b.type = 'button'; b.addEventListener('click', fn); return b;
    }
    const bundles = modules.boot(win, {sidebar:$('results-module-sidebar'), reader:$('results-module-content'), viewport,
      beforeTab:settingsLink, footer:$('results-list-footer'), el, link, button, navigate,
      openSidebar:() => setSidebar(true), collapseSidebar:() => { if (narrow.matches) setSidebar(false); },
      getToken:() => {
        if (!connected) throw {status:401};
        return token;
      },
      authFailure:() => disconnect(session?.test_no_auth ? '连接失效，请重新连接 Ear。' : '令牌无效或已失效，请重新输入。')});
    const settings = win.EarResultsSettings(win, item => {
      navigate(settingsHref(item));
    }, (key, receipt) => navigate(modules.moduleHref(key, receipt)));

    function settingsHref(item) {
      const q = new URLSearchParams({view:'settings'});
      if (item) q.set('item',item);
      return ROOT + '?' + q;
    }
    function discoverBundles() {
      if (discovery) return discovery.promise;
      const state = {controller:new win.AbortController()};
      discovery = state;
      state.promise = bundles.discover(state.controller.signal, isPreview() && connected ? token : null).then(views => {
        if (discovery === state) bundles.paint(views);
        return views;
      }).catch(error => {
        if (discovery === state) discovery = null;
        throw error;
      });
      return state.promise;
    }
    function hidePersonal() {
      personal.hide(); inPersonal = false;
      $('user-modules-panel').hidden = true;
      personalLink.removeAttribute('aria-current');
    }
    function stopData() {
      ++stamp;
      connected = false; token = null;
      connecting?.abort(); connecting = null;
      discovery?.controller.abort(); discovery = null;
      settings.hide(); inSettings = false; settingsLink.removeAttribute('aria-current');
      hidePersonal(); personal.reset(); personalLink.hidden = true;
      bundles.reset();
      $('token').value = '';
      account = null; session = baseSession;
      $('multiuser-account').hidden = true;
      $('multiuser-subject').textContent = '';
    }
    function disconnect(message) {
      stopData();
      board.hidden = true; $('connection').hidden = false;
      $('connect-form').hidden = session?.test_no_auth !== false;
      $('reconnect').hidden = session?.test_no_auth === false;
      $('connection-status').textContent = message;
    }
    function showBoard() {
      $('connection').hidden = true; board.hidden = false;
      $('multiuser-account').hidden = !account;
      $('multiuser-subject').textContent = account ? `当前预览账号：${account}` : '';
      personalLink.hidden = !canUsePersonal();
    }
    async function discover() {
      baseSession = null; disconnect('正在连接 Ear…'); $('reconnect').hidden = true;
      const controller = connecting = new win.AbortController();
      try {
        const data = await modules.publicGet(win, '/v1/session', controller.signal);
        if (controller.signal.aborted) return;
        if (typeof data?.test_no_auth !== 'boolean') throw Error('Invalid session');
        session = baseSession = Object.freeze({...data});
        connected = data.test_no_auth;
        void renderRoute();
      } catch (_) {
        if (!controller.signal.aborted) disconnect('无法连接 Ear。请重新连接。');
      } finally {
        if (connecting === controller) connecting = null;
      }
    }
    async function renderRoute(focus = false, notice = '') {
      if (!session) return;
      if (isPreview() && !connected) { disconnect(previewPrompt); return; }
      const route = modules.parseRoute(win.location.search);
      const current = ++stamp;
      const personalRoute = win.location.pathname + win.location.search === PERSONAL;
      if (!personalRoute) hidePersonal();
      if (personalRoute && canUsePersonal()) {
        if (inSettings) {
          settings.hide(); inSettings = false; settingsLink.removeAttribute('aria-current');
        }
        bundles.hide(); bundles.select(null);
        showBoard();
        inPersonal = true;
        personalLink.setAttribute('aria-current','page');
        $('user-modules-panel').hidden = false;
        viewport.setAttribute('aria-labelledby','user-modules-heading');
        viewport.removeAttribute('aria-label');
        viewport.scrollTop = 0;
        personal.show();
      } else if (route.kind === 'settings') {
        bundles.hide(); bundles.select(null);
        if (!inSettings) {
          if (narrow.matches) narrowSidebar = true;
          else wideSidebar = true;
          viewport.scrollTop = 0; panel.scrollTop = 0;
        }
        inSettings = true;
        showBoard(); settingsLink.setAttribute('aria-current','page');
        settings.show(route.key, new URL(settingsHref(),win.location.origin).search);
        void discoverBundles().catch(() => {});
      } else {
        if (!connected) { disconnect(tokenPrompt); return; }
        if (inSettings) {
          settings.hide(); inSettings = false; settingsLink.removeAttribute('aria-current');
        }
        showBoard();
        viewport.removeAttribute('aria-labelledby');
        viewport.setAttribute('aria-label','内容');
        viewport.scrollTop = 0; panel.scrollTop = 0;
        bundles.select(null); bundles.status('正在读取可用页面…');
        syncSidebar();
        try {
          const views = await discoverBundles();
          if (current !== stamp) return;
          const home = modules.homeView(views);
          const view = route.kind === 'home' ? home : views.get(route.key);
          if (view) {
            bundles.select(view.key, modules.queryHref(view, home, route.query));
            viewport.setAttribute('aria-label',view.label);
            void bundles.show(view, home, route.query, session, notice);
          } else if (route.kind === 'home') bundles.status('请从导航栏选择页面或打开设置。','结果浏览');
          else bundles.status('无法打开未知或未登记的模块。','模块不可用');
        } catch (_) {
          if (current === stamp) bundles.status('暂时无法读取页面目录。','模块不可用');
        }
      }
      syncSidebar();
      if (focus && !pane.inert) viewport.focus({preventScroll:true});
    }
    function navigate(target, {focus = true, keepSidebar = false, notice = ''} = {}) {
      if (!keepSidebar && narrow.matches) narrowSidebar = false;
      if (target !== win.location.pathname + win.location.search) win.history.pushState({},'',target);
      else if (!notice) {
        syncSidebar();
        if (focus && !pane.inert) viewport.focus({preventScroll:true});
        return;
      }
      void renderRoute(focus,notice);
    }
    win.history.scrollRestoration = 'manual';
    win.addEventListener('popstate', () => { narrowSidebar = false; void renderRoute(true); });
    win.addEventListener('pagehide', () => disconnect('正在连接 Ear…'));
    win.addEventListener('pageshow', e => { if (e.persisted) void discover(); });
    $('connect-form').addEventListener('submit', async e => {
      e.preventDefault();
      const value = $('token').value; $('token').value = '';
      if (session?.test_no_auth !== false || (isPreview() && connected)) return;
      if (!TOKEN.test(value)) { disconnect('请输入有效的 API 令牌。'); $('token').focus(); return; }
      if (!isPreview()) { token = value; connected = true; void renderRoute(); return; }
      connecting?.abort();
      const controller = connecting = new win.AbortController();
      $('connection-status').textContent = '正在验证预览账号…';
      try {
        const identity = await previewGet(value, controller.signal, '/v1/me');
        if (identity?.role !== 'user' || typeof identity.subject !== 'string' ||
            !/^[A-Za-z0-9_-]{1,64}$/.test(identity.subject)) throw Error('Invalid account');
        if (controller !== connecting || controller.signal.aborted) return;
        const capabilities = await previewGet(value, controller.signal, '/v1/session');
        if (capabilities?.test_no_auth !== false) throw Error('Invalid session');
        if (controller !== connecting || controller.signal.aborted) return;
        session = Object.freeze({...capabilities, multiuser_preview:true});
        token = value; account = identity.subject; connected = true;
        void renderRoute();
      } catch (error) {
        if (controller === connecting && !controller.signal.aborted) {
          disconnect(error?.status === 401 || error?.status === 403
            ? '访问令牌无效，请重试。' : '暂时无法连接预览账号，请重试。');
        }
      } finally {
        if (controller === connecting) connecting = null;
      }
    });
    $('reconnect').addEventListener('click', discover);
    $('multiuser-switch').addEventListener('click', () => {
      if (!isPreview()) return;
      win.history.replaceState({}, '', ROOT);
      disconnect(previewPrompt); $('token').focus();
    });
    settingsLink.addEventListener('click', e => {
      if (!plainClick(e)) return;
      e.preventDefault();
      if (inSettings) setSidebar(true);
      else navigate(settingsHref(), {focus:false});
    });
    personalLink.addEventListener('click', e => {
      if (!plainClick(e)) return;
      e.preventDefault();
      if (canUsePersonal()) navigate(PERSONAL);
    });
    $('user-modules-back').addEventListener('click', e => {
      if (!plainClick(e)) return;
      e.preventDefault(); navigate(ROOT);
    });
    toggle.addEventListener('click', () => setSidebar(!isOpen()));
    narrow.addEventListener('change', syncSidebar);
    doc.addEventListener('keydown', e => {
      if (e.key === 'Escape' && !inPersonal && narrow.matches && narrowSidebar && !board.hidden && !e.defaultPrevented) {
        setSidebar(false); toggle.focus({preventScroll:true});
      }
    });
    void discover();
  }
  return {boot};
});
