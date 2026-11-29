/* Ear Web shell: connection, settings, and installed view navigation. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory(require('./results-modules.js'));
  else factory(root.EarResultsModules).boot(root);
})(typeof window !== 'undefined' ? window : globalThis, function (modules) {
  'use strict';
  const ROOT = '/results/';
  const TOKEN = /^[A-Za-z0-9_-]{43}$/;
  const plainClick = e => !e.button && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey && !e.defaultPrevented;
  const tokenPrompt = '输入 API 令牌以继续。令牌只在当前页面内存中保留。';

  function boot(win) {
    const doc = win.document, $ = id => doc.getElementById(id);
    const board = $('board'), viewport = $('reader'), pane = $('reader-pane'), panel = $('week-sidebar');
    const settingsLink = $('settings-link'), toggle = $('sidebar-toggle');
    const narrow = win.matchMedia('(max-width: 720px)');
    let wideSidebar = true, narrowSidebar = false;
    let session = null, token = null, connected = false, inSettings = false;
    let connecting, discovery, stamp = 0;
    const isOpen = () => narrow.matches ? narrowSidebar : wideSidebar;

    function syncSidebar() {
      const open = isOpen(), obstructed = narrow.matches && open;
      if ((!open && panel.contains(doc.activeElement)) || (obstructed && pane.contains(doc.activeElement))) {
        toggle.focus({preventScroll:true});
      }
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
      state.promise = bundles.discover(state.controller.signal).then(views => {
        if (discovery === state) bundles.paint(views);
        return views;
      }).catch(error => {
        if (discovery === state) discovery = null;
        throw error;
      });
      return state.promise;
    }
    function stopData() {
      ++stamp;
      connecting?.abort(); connecting = null;
      discovery?.controller.abort(); discovery = null;
      settings.hide(); inSettings = false; settingsLink.removeAttribute('aria-current');
      bundles.reset();
      connected = false; token = null;
      $('token').value = '';
    }
    function disconnect(message) {
      stopData();
      board.hidden = true; $('connection').hidden = false;
      $('connect-form').hidden = session?.test_no_auth !== false;
      $('reconnect').hidden = session?.test_no_auth === false;
      $('connection-status').textContent = message;
    }
    function showBoard() { $('connection').hidden = true; board.hidden = false; }
    async function discover() {
      session = null; disconnect('正在连接 Ear…'); $('reconnect').hidden = true;
      const controller = connecting = new win.AbortController();
      try {
        const data = await modules.publicGet(win, '/v1/session', controller.signal);
        if (controller.signal.aborted) return;
        if (typeof data?.test_no_auth !== 'boolean') throw Error('Invalid session');
        session = Object.freeze({...data});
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
      const route = modules.parseRoute(win.location.search);
      const current = ++stamp;
      if (route.kind === 'settings') {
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
    $('connect-form').addEventListener('submit', e => {
      e.preventDefault();
      const value = $('token').value; $('token').value = '';
      if (session?.test_no_auth !== false) return;
      if (!TOKEN.test(value)) { disconnect('请输入有效的 API 令牌。'); $('token').focus(); return; }
      token = value; connected = true; void renderRoute();
    });
    $('reconnect').addEventListener('click', discover);
    settingsLink.addEventListener('click', e => {
      if (!plainClick(e)) return;
      e.preventDefault();
      if (inSettings) setSidebar(true);
      else navigate(settingsHref(), {focus:false});
    });
    toggle.addEventListener('click', () => setSidebar(!isOpen()));
    narrow.addEventListener('change', syncSidebar);
    doc.addEventListener('keydown', e => {
      if (e.key === 'Escape' && narrow.matches && narrowSidebar && !board.hidden && !e.defaultPrevented) {
        setSidebar(false); toggle.focus({preventScroll:true});
      }
    });
    void discover();
  }
  return {boot};
});
