/* Ear Web shell: connection, settings, and installed view navigation. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) {
    module.exports = factory(require('./results-modules.js'),require('./results-user-modules.js').mount);
  } else factory(root.EarResultsModules,root.EarUserModules).boot(root);
})(typeof window !== 'undefined' ? window : globalThis, function (modules, mountPersonal) {
  'use strict';
  const ROOT = '/results/';
  const LEGACY_PERSONAL = ROOT + '?view=user-modules';
  const TOKEN = /^[A-Za-z0-9_-]{43}$/;
  const plainClick = e => !e.button && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey && !e.defaultPrevented;
  const tokenPrompt = '输入 API 令牌以继续。令牌只在当前页面内存中保留。';
  const previewPrompt = '多用户预览 · 仅含合成数据。请输入账号的访问令牌。';
  const managedPrompt = '请输入受管账号的 API 访问令牌（普通账号或管理员）。令牌只在当前页面内存中保留。';
  const accountPrompt = '请输入普通账号的 API 访问令牌。令牌只在当前页面内存中保留。';

  function boot(win) {
    const doc = win.document, $ = id => doc.getElementById(id);
    const board = $('board'), viewport = $('reader'), pane = $('reader-pane'), panel = $('week-sidebar');
    const settingsLink = $('settings-link'), toggle = $('sidebar-toggle');
    const connection = $('connection'), accountPanel = $('account-settings-panel');
    const laneStatus = $('managed-lane-status');
    const narrow = win.matchMedia('(max-width: 720px)');
    let wideSidebar = true, narrowSidebar = false;
    let session = null, token = null, connected = false, inSettings = false;
    let connecting, discovery, policyRefresh, policyDirty = false, stamp = 0, account = null;
    let baseSession = null, loginTarget = ROOT, role = null, personalLaneUnavailable = false;
    const isPreview = () => baseSession?.multiuser_preview === true;
    const isFormal = () => baseSession?.multiuser === true;
    const isMultiuser = () => isFormal() || isPreview();
    const isManaged = () => isFormal() && baseSession?.managed_accounts === true;
    const loginPrompt = () => isManaged() ? managedPrompt : accountPrompt;
    const tokenRejected = '令牌无效或已失效，请重新输入。';
    const accountGet = (value, signal, path) => win.EarModuleUI.scopedRequest(win,
      (method, target) => method === 'GET' && ['/v1/me', '/v1/session'].includes(target),
      () => value)(path, signal);
    async function loginCapabilities(value, signal) {
      if (!isManaged()) return accountGet(value, signal, '/v1/session');
      // Only this authenticated, fixed-path GET distinguishes the two kinds of 503.
      const res = await win.fetch('/v1/session', {method:'GET', mode:'same-origin', redirect:'error',
        credentials:'omit', cache:'no-store', referrerPolicy:'no-referrer',
        headers:{Accept:'application/json', Authorization:'Bearer ' + value},
        signal:win.AbortSignal.any([signal, win.AbortSignal.timeout(15000)])});
      if (res.status === 503 && (await res.json().catch(() => null))?.code === 'personal_lane_unavailable') {
        return null;
      }
      if (!res.ok) throw {status:res.status};
      const data = await res.json();
      if (!data) throw Error('Invalid session');
      return data;
    }
    const canUsePersonal = () => isPreview() && connected && account !== null && session?.user_modules === true;
    const personal = mountPersonal(win, $('user-modules-content'), () => {
      if (!canUsePersonal() || !inSettings || !TOKEN.test(token ?? '')) throw {status:401};
      return token;
    }, () => disconnect('访问令牌已失效，请重新连接预览账号。'));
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
    }, (key, receipt) => navigate(modules.moduleHref(key, receipt)), {
      account: {
        show() {
          $('multiuser-subject').textContent = connected ? account ?? '' : '';
          const roleLine = $('managed-current-role');
          if (roleLine) {
            roleLine.hidden = !(isManaged() && connected);
            roleLine.textContent = roleLine.hidden ? '' : '角色：' + (role === 'admin' ? '管理员' : '普通账号');
          }
          if (isFormal()) {
            const switchButton = $('multiuser-switch');
            $('multiuser-subject').parentElement.hidden = !connected;
            switchButton.previousElementSibling.hidden = switchButton.hidden = !connected;
          }
        },
        hide() {
          $('multiuser-subject').textContent = '';
          const roleLine = $('managed-current-role');
          if (roleLine) {
            roleLine.textContent = ''; roleLine.hidden = true;
          }
        },
      },
      'user-modules': personal,
    }, () => connected && inSettings && isFormal() && !personalLaneUnavailable ? token : null, {
      getToken:() => connected && inSettings && isManaged() && role === 'admin' ? token : null,
      onFailure(error) {
        if (error?.status === 401) disconnect(tokenRejected);
        else if (error?.status === 403 && error.code === 'admin_required') {
          disconnect('管理员权限已变更，请重新登录。');
        }
      },
      onAccountChange(record) {
        if (record.subject === account && (record.role !== role || record.state !== 'active')) {
          disconnect('当前账号的角色或状态已变更，请重新登录。');
        }
      }
    });

    function settingsHref(item) {
      const q = new URLSearchParams({view:'settings'});
      if (item) q.set('item',item);
      return ROOT + '?' + q;
    }
    function discoverBundles() {
      if (discovery) return discovery.promise;
      const state = {controller:new win.AbortController()};
      discovery = state;
      state.promise = bundles.discover(state.controller.signal, isMultiuser() && connected ? token : null).then(views => {
        if (discovery === state) bundles.paint(views);
        return views;
      }).catch(error => {
        if (discovery === state) discovery = null;
        throw error;
      });
      return state.promise;
    }
    function refreshPolicySession() {
      if (!policyDirty) return;
      if (policyRefresh) return policyRefresh.promise;
      const state = policyRefresh = {controller:new win.AbortController()};
      state.promise = accountGet(token, state.controller.signal, '/v1/session').then(data => {
        if (policyRefresh !== state) return;
        if (data?.multiuser !== true || data.test_no_auth !== false || data.multiuser_preview === true) throw Error();
        session = Object.freeze({...data}); policyDirty = false;
      }).finally(() => { if (policyRefresh === state) policyRefresh = null; });
      return state.promise;
    }
    function stopData() {
      ++stamp;
      connected = false; token = null;
      connecting?.abort(); connecting = null;
      discovery?.controller.abort(); discovery = null;
      policyRefresh?.controller.abort(); policyRefresh = null; policyDirty = false;
      if (isFormal()) settings.reset();
      else settings.hide();
      inSettings = false; settingsLink.removeAttribute('aria-current');
      personal.reset();
      bundles.reset();
      $('token').value = '';
      account = role = null; personalLaneUnavailable = false; session = baseSession;
      if (laneStatus) laneStatus.hidden = true;
      $('multiuser-subject').textContent = '';
    }
    function disconnect(message) {
      stopData();
      $('connect-form').hidden = session?.test_no_auth !== false;
      $('reconnect').hidden = session?.test_no_auth === false;
      $('connection-status').textContent = message;
      if (isFormal()) {
        void renderRoute();
      } else {
        board.hidden = true; connection.hidden = false;
      }
    }
    function showBoard() {
      connection.hidden = !isFormal() || connected; board.hidden = false;
    }
    async function discover() {
      if (isFormal()) board.before(connection);
      baseSession = null; disconnect('正在连接 Ear…'); $('reconnect').hidden = true;
      const controller = connecting = new win.AbortController();
      try {
        const data = await modules.publicGet(win, '/v1/session', controller.signal);
        if (controller.signal.aborted) return;
        const formal = data?.multiuser === true, preview = data?.multiuser_preview === true;
        if (typeof data?.test_no_auth !== 'boolean' ||
            ((formal || preview) && data.test_no_auth) || (formal && preview)) throw Error('Invalid session');
        session = baseSession = Object.freeze({...data});
        connected = data.test_no_auth;
        if (formal) {
          const entry = win.location.pathname + win.location.search;
          loginTarget = entry === settingsHref('account') ? ROOT : entry;
          accountPanel.append(connection);
          disconnect(loginPrompt());
        } else void renderRoute();
      } catch (_) {
        if (!controller.signal.aborted) disconnect('无法连接 Ear。请重新连接。');
      } finally {
        if (connecting === controller) connecting = null;
      }
    }
    async function renderRoute(focus = false, notice = '') {
      if (!session) return;
      if (isPreview() && !connected) { disconnect(previewPrompt); return; }
      const signingIn = isFormal() && !connected;
      if (signingIn && win.location.pathname + win.location.search !== settingsHref('account')) {
        win.history.replaceState({}, '', settingsHref('account'));
      }
      if (canUsePersonal() && win.location.pathname + win.location.search === LEGACY_PERSONAL) {
        win.history.replaceState({}, '', settingsHref('user-modules'));
      }
      let route = modules.parseRoute(win.location.search);
      if (personalLaneUnavailable && route.kind !== 'settings') {
        win.history.replaceState({}, '', settingsHref('account'));
        route = modules.parseRoute(win.location.search);
      }
      const current = ++stamp;
      if (route.kind === 'settings') {
        bundles.hide(); bundles.select(null);
        if (!inSettings) {
          if (narrow.matches) narrowSidebar = !signingIn && !personalLaneUnavailable;
          else wideSidebar = true;
          viewport.scrollTop = 0; panel.scrollTop = 0;
        }
        inSettings = true;
        showBoard(); settingsLink.setAttribute('aria-current','page');
        if (laneStatus) laneStatus.hidden = !personalLaneUnavailable;
        settings.show(route.key, new URL(settingsHref(),win.location.origin).search, {
          account: isFormal() || (isPreview() && connected && account !== null),
          modules: canUsePersonal(),
          formal: isFormal(), token,
          managed: isManaged(), managedAdmin: isManaged() && connected && role === 'admin',
          personalLaneUnavailable,
          accountModuleControls: session.account_module_controls === true,
          accountModelSettings: session.account_model_settings === true,
        });
        if (!signingIn && !personalLaneUnavailable) void discoverBundles().catch(() => {});
      } else {
        if (!connected) { disconnect(tokenPrompt); return; }
        if (inSettings) {
          settings.hide(); inSettings = false; settingsLink.removeAttribute('aria-current');
          if (isFormal() && session.account_module_controls === true) {
            // A preference or the global ceiling may have changed in settings.
            // Re-read both the filtered catalog and policy-dependent capabilities.
            discovery?.controller.abort(); discovery = null;
            policyRefresh?.controller.abort(); policyRefresh = null; policyDirty = true;
            bundles.paint(new Map());
          }
        }
        showBoard();
        viewport.removeAttribute('aria-labelledby');
        viewport.setAttribute('aria-label','内容');
        viewport.scrollTop = 0; panel.scrollTop = 0;
        bundles.select(null); bundles.status('正在读取可用页面…');
        syncSidebar();
        try {
          const [views] = await Promise.all([discoverBundles(), refreshPolicySession()]);
          if (current !== stamp) return;
          const home = modules.homeView(views);
          const view = route.kind === 'home' ? home : views.get(route.key);
          if (view) {
            bundles.select(view.key, modules.queryHref(view, home, route.query));
            viewport.setAttribute('aria-label',view.label);
            void bundles.show(view, home, route.query, session, notice);
          } else if (route.kind === 'home') bundles.status('请从导航栏选择页面或打开设置。','结果浏览');
          else bundles.status('无法打开未知或未登记的模块。','模块不可用');
        } catch (error) {
          if (current !== stamp) return;
          if (error?.status === 401 && isFormal()) disconnect('令牌无效或已失效，请重新输入。');
          else bundles.status('暂时无法读取页面目录。','模块不可用');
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
      if (session?.test_no_auth !== false || (isMultiuser() && connected)) return;
      if (!TOKEN.test(value)) { disconnect('请输入有效的 API 令牌。'); $('token').focus(); return; }
      if (!isMultiuser()) { token = value; connected = true; void renderRoute(); return; }
      const formal = isFormal(), managed = isManaged();
      connecting?.abort();
      const controller = connecting = new win.AbortController();
      $('connection-status').textContent = formal ? '正在验证账号…' : '正在验证预览账号…';
      try {
        const identity = await accountGet(value, controller.signal, '/v1/me');
        const subject = identity?.subject;
        if ((identity?.role !== 'user' && !(managed && identity?.role === 'admin')) ||
            typeof subject !== 'string' || (managed
              ? !/^[a-z0-9][a-z0-9_-]{0,31}$/.test(subject) || /[^a-z0-9_-]/.test(subject)
              : !/^[A-Za-z0-9_-]{1,64}$/.test(subject))) {
          if (formal) throw {status:403};
          throw Error('Invalid account');
        }
        if (controller !== connecting || controller.signal.aborted) return;
        const capabilities = await loginCapabilities(value, controller.signal);
        const noLane = managed && capabilities === null;
        if (!noLane && (capabilities?.test_no_auth !== false || (formal &&
            (capabilities.multiuser !== true || capabilities.multiuser_preview === true)))) throw Error('Invalid session');
        if (controller !== connecting || controller.signal.aborted) return;
        session = noLane ? baseSession : Object.freeze(formal ? {...capabilities} : {...capabilities, multiuser_preview:true});
        personalLaneUnavailable = noLane;
        token = value; account = subject; role = identity.role; connected = true;
        if (formal) {
          settings.hide(); inSettings = false;
          win.history.replaceState({}, '', loginTarget);
          loginTarget = ROOT;
        }
        void renderRoute(formal);
      } catch (error) {
        if (controller === connecting && !controller.signal.aborted) {
          disconnect(error?.status === 401 || error?.status === 403
            ? (managed ? '无法使用此令牌登录受管账号。' : formal ? '无法使用此令牌登录，请输入普通账号的访问令牌。' : '访问令牌无效，请重试。')
            : (formal ? '暂时无法连接账号，请重试。' : '暂时无法连接预览账号，请重试。'));
          if (formal) $('token').focus();
        }
      } finally {
        if (controller === connecting) connecting = null;
      }
    });
    $('reconnect').addEventListener('click', discover);
    $('multiuser-switch').addEventListener('click', () => {
      if (!isMultiuser() || !connected) return;
      if (isFormal()) disconnect(loginPrompt());
      else {
        win.history.replaceState({}, '', ROOT);
        disconnect(previewPrompt);
      }
      $('token').focus();
    });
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
