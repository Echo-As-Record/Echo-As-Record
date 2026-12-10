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
  const ACCOUNT_RUNTIME = '/v1/settings/account-runtime';
  function runtimePollDelay(attempt) {
    // Twelve half-second checks followed by 27 two-second checks: 60 s total.
    return attempt < 12 ? 500 : attempt < 39 ? 2000 : null;
  }
  const runtimeMessages = new Map([
    ['uninitialized', '尚未初始化个人数据环境。初始化后可使用此账号的个人功能。'],
    ['pending', '正在初始化个人数据环境…'],
    ['ready', '个人数据环境已就绪。'],
    ['blocked', '暂无法初始化个人数据环境。请联系管理员。'],
  ]);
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
    const runtimePanel = $('account-runtime'), runtimeStatus = $('account-runtime-status');
    const runtimeInit = $('account-runtime-initialize'), runtimeRefresh = $('account-runtime-refresh');
    const narrow = win.matchMedia('(max-width: 720px)');
    let wideSidebar = true, narrowSidebar = false;
    let session = null, token = null, connected = false, inSettings = false;
    let connecting, discovery, policyRefresh, policyDirty = false, stamp = 0, account = null;
    let baseSession = null, loginTarget = ROOT, role = null, personalLaneUnavailable = false;
    let runtimeState = null, runtimeRequest = null, runtimeTimer = null, runtimePolls = 0;
    const isPreview = () => baseSession?.multiuser_preview === true;
    const isFormal = () => baseSession?.multiuser === true;
    const isMultiuser = () => isFormal() || isPreview();
    const isManaged = () => isFormal() && baseSession?.managed_accounts === true;
    const hasRuntime = () => isManaged() && baseSession.managed_account_runtime === true;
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
      moduleSettingsLink:view => {
        if (!view.systemSettings || !isManaged() || !connected || role !== 'admin') return null;
        const target = settingsHref(`system-parameters-${view.id}`);
        return link('模块系统参数（管理员）', target, 'day', () => navigate(target));
      },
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
          showRuntime();
        },
        hide() {
          hideRuntime();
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
      onModulePolicyChange() {
        if (!connected || !inSettings || personalLaneUnavailable) return;
        discovery?.controller.abort(); discovery = null;
        void discoverBundles().catch(() => {});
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
    // A machine with only loopback can report navigator.onLine=false even
    // while the authenticated local server is answering. Scope that evidence
    // to this login. A subsequent connectivity change still invalidates it.
    let offlineLoopbackLogin = false;
    const online = () => win.navigator?.onLine !== false || offlineLoopbackLogin;
    const runtimeVisible = () => hasRuntime() && connected && !runtimePanel.hidden && !doc.hidden;
    function paintRuntime(message) {
      if (runtimeStatus.textContent !== message) runtimeStatus.textContent = message;
      const canInitialize = personalLaneUnavailable && runtimeState === 'uninitialized';
      runtimeInit.hidden = !canInitialize;
      runtimeInit.disabled = !canInitialize || !!runtimeRequest || !runtimeVisible() || !online();
      runtimeRefresh.disabled = !!runtimeRequest || !runtimeVisible() || !online();
    }
    function cancelRuntimePoll() {
      if (runtimeTimer !== null) win.clearTimeout(runtimeTimer);
      runtimeTimer = null;
    }
    function cancelRuntimeRequest() {
      const request = runtimeRequest;
      runtimeRequest = null;
      request?.controller.abort();
    }
    function hideRuntime() {
      cancelRuntimePoll(); cancelRuntimeRequest();
      runtimeState = null; runtimePanel.hidden = true;
      paintRuntime('');
    }
    function showRuntime() {
      if (!hasRuntime() || !connected) return;
      runtimePanel.hidden = false;
      if (!online()) paintRuntime('当前离线，无法检查初始化状态。');
      else if (runtimeState === 'ready') paintRuntime(runtimeMessages.get('ready'));
      else if (doc.hidden) paintRuntime('等待检查初始化状态。');
      else void checkRuntime();
    }
    async function checkRuntime({initialize = false, poll = false} = {}) {
      if (!runtimeVisible() || !online() || runtimeRequest || !TOKEN.test(token ?? '') ||
          (initialize && (!personalLaneUnavailable || runtimeState !== 'uninitialized'))) return;
      cancelRuntimePoll();
      if (!poll) runtimePolls = 0;
      const bearer = token, request = runtimeRequest = {controller:new win.AbortController(), initialize};
      const signal = win.AbortSignal.any([request.controller.signal, win.AbortSignal.timeout(15000)]);
      const headers = {Accept:'application/json', Authorization:'Bearer ' + bearer};
      if (initialize) headers['Content-Type'] = 'application/json';
      runtimeState = null;
      let message = initialize ? '正在提交初始化…' : poll ? runtimeMessages.get('pending') : '正在检查初始化状态…';
      let checkingSession = false;
      paintRuntime(message);
      try {
        const response = await win.fetch(ACCOUNT_RUNTIME, {
          method:initialize ? 'POST' : 'GET', body:initialize ? '{}' : undefined, headers, signal,
          mode:'same-origin', redirect:'error', credentials:'omit', cache:'no-store', referrerPolicy:'no-referrer',
        });
        if (runtimeRequest !== request) return;
        signal.throwIfAborted();
        if (!response.ok && !(initialize && response.status === 503)) throw {status:response.status};
        const body = await response.json();
        // A response body may already have been buffered when the account switched.
        if (runtimeRequest !== request) return;
        signal.throwIfAborted();
        if (!response.ok) {
          if (body?.code !== 'standby_slot_unavailable') throw {status:response.status};
          runtimeState = 'uninitialized'; // This specific POST rejection guarantees no submission.
          message = '个人环境正在准备，尚未开通，请稍后再试';
          return;
        }
        const state = body?.state;
        if (!runtimeMessages.has(state) || response.status !== (initialize && state === 'pending' ? 202 : 200)) throw Error();
        // Provisioning status alone cannot unlock the personal lane.
        if (state === 'ready' && personalLaneUnavailable) {
          checkingSession = true;
          message = '初始化服务已报告就绪，但仍无法进入个人数据环境。请重新检查状态。';
          if (!runtimeVisible()) return;
          const data = await loginCapabilities(bearer, signal);
          if (runtimeRequest !== request) return;
          signal.throwIfAborted();
          if (data?.test_no_auth !== false || data.multiuser !== true || data.multiuser_preview === true) return;
          personalLaneUnavailable = false;
          session = Object.freeze({...data});
          runtimeRequest = null;
          discovery?.controller.abort(); discovery = null;
          bundles.reset();
          settings.reset(); // Lane-less settings navigation was marked loaded without fetching it.
          runtimeState = 'ready';
          void renderRoute();
          return;
        }
        runtimeState = state;
        message = runtimeMessages.get(state);
      } catch (error) {
        if (runtimeRequest !== request) return;
        if (error?.status === 401) { disconnect(tokenRejected); return; }
        if (!checkingSession) {
          message = error?.status === 404 ? '当前部署未开放个人数据环境初始化。'
            : initialize ? '无法确认是否已提交初始化。请重新检查状态，不要直接重试。'
            : '暂时无法读取初始化状态。请重新检查。';
        }
      } finally {
        if (runtimeRequest === request) {
          runtimeRequest = null;
          if (runtimeState === 'pending' && runtimeVisible() && online()) {
            const delay = runtimePollDelay(runtimePolls++);
            if (delay !== null) {
              runtimeTimer = win.setTimeout(() => {
                runtimeTimer = null;
                void checkRuntime({poll:true});
              }, delay);
            } else message = '初始化仍在进行。请稍后重新检查状态。';
          }
          paintRuntime(message);
        }
      }
    }
    function stopData() {
      ++stamp;
      connected = false; token = null;
      hideRuntime();
      connecting?.abort(); connecting = null;
      discovery?.controller.abort(); discovery = null;
      policyRefresh?.controller.abort(); policyRefresh = null; policyDirty = false;
      if (isFormal()) settings.reset();
      else settings.hide();
      inSettings = false; settingsLink.removeAttribute('aria-current');
      personal.reset();
      bundles.reset();
      $('token').value = '';
      offlineLoopbackLogin = false;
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
        if (laneStatus) {
          laneStatus.hidden = !personalLaneUnavailable;
          laneStatus.textContent = hasRuntime()
            ? '个人数据环境尚不可用。你可以在账号设置中检查状态，但目前不能使用个人功能。'
            : '此账号未配置个人数据环境。你仍可查看账号身份及有权访问的设置，但不能浏览个人结果或使用个人模块。';
        }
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
            void bundles.show(view, home, route.query, Object.freeze({...session, managed_account_runtime:hasRuntime() && !personalLaneUnavailable}), notice);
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
        offlineLoopbackLogin = managed && win.navigator?.onLine === false &&
          ['127.0.0.1', 'localhost', '[::1]'].includes(win.location.hostname);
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
    runtimeInit.addEventListener('click', () => void checkRuntime({initialize:true}));
    runtimeRefresh.addEventListener('click', () => void checkRuntime());
    doc.addEventListener('visibilitychange', () => {
      if (runtimePanel.hidden) return;
      if (doc.hidden) {
        cancelRuntimePoll();
        if (!runtimeRequest?.initialize) cancelRuntimeRequest();
      } else void checkRuntime();
    });
    win.addEventListener('offline', () => {
      offlineLoopbackLogin = false;
      if (runtimePanel.hidden) return;
      cancelRuntimePoll(); cancelRuntimeRequest();
      runtimeState = null;
      paintRuntime('当前离线，无法检查初始化状态。');
    });
    win.addEventListener('online', () => { offlineLoopbackLogin = false; void checkRuntime(); });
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
  return {boot, runtimePollDelay};
});
