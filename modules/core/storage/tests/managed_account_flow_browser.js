/* C32 UI driver. Private JSON lines on stdio; never prints tokens to diagnostics. */
'use strict';
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const fs = require('node:fs/promises');
const path = require('node:path');
const readline = require('node:readline');
const {setTimeout: sleep} = require('node:timers/promises');

const accounts = '/v1/settings/accounts';
const runtime = '/v1/settings/account-runtime';
const uploads = '/v1/recording-uploads';
const feedback = '/v1/feedback';
const uuid7 = '[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}';
const statusRoute = new RegExp(`^${feedback}/(${uuid7})/status$`);
function requireThat(ok, label) { if (!ok) throw Error(label); }
async function waitFor(label, check, timeout = 12000) {
  const deadline = Date.now() + timeout;
  do { if (await check()) return; await sleep(60); } while (Date.now() < deadline);
  throw Error(`${label} was not observed`);
}

async function main() {
  const [chrome, profile, origin, date] = process.argv.slice(2);
  requireThat(/^http:\/\/127\.0\.0\.1:[0-9]+$/.test(origin), 'non-loopback browser origin');
  const browser = spawn(chrome, [
    '--headless', '--no-sandbox', '--disable-gpu', '--no-first-run', '--window-size=1400,950',
    '--disable-background-networking', '--disable-extensions', '--no-proxy-server',
    '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
    `--user-data-dir=${profile}`, 'about:blank',
  ], {stdio:'ignore'});
  browser.on('error', () => {});
  let socket, commands;
  try {
    let port;
    await waitFor('Chromium DevTools startup', async () => {
      try { [port] = (await fs.readFile(path.join(profile, 'DevToolsActivePort'), 'utf8')).split('\n'); }
      catch (error) { if (error.code !== 'ENOENT') throw Error('cannot read DevTools port'); }
      return /^[0-9]+$/.test(port);
    });
    const tabs = await (await fetch(`http://127.0.0.1:${port}/json/list`, {signal:AbortSignal.timeout(3000)})).json();
    socket = new WebSocket(tabs.find(t => t.type === 'page').webSocketDebuggerUrl);
    socket.addEventListener('error', () => {});
    await once(socket, 'open', {signal:AbortSignal.timeout(3000)});
    const pending = new Map(), posts = new Map(), statusReads = [];
    let next = 0, paused;
    socket.addEventListener('message', e => {
      const {id, result, error, method, params} = JSON.parse(e.data);
      pending.get(id)?.(error ? null : result);
      if (method === 'Network.requestWillBeSent') {
        const {method:verb, url, postData} = params.request;
        if (verb === 'POST') {
          for (const route of [accounts, runtime, uploads, feedback]) {
            if (url === origin + route) posts.set(params.requestId, {route, body:route === feedback ? postData : null});
          }
        } else if (verb === 'GET' && url.startsWith(origin + '/')) {
          const match = statusRoute.exec(url.slice(origin.length));
          if (match) statusReads.push(match[1]);
        }
      }
      if (method === 'Fetch.requestPaused') paused = params;
      if (method === 'Network.responseReceived' && posts.has(params.requestId)) {
        posts.get(params.requestId).status = params.response.status;
      }
    });
    function cdp(method, params = {}) {
      const id = ++next;
      return new Promise((resolve, reject) => {
        const deadline = setTimeout(() => { pending.delete(id); reject(Error('DevTools timeout')); }, 3500);
        pending.set(id, value => {
          clearTimeout(deadline); pending.delete(id);
          if (value === null) reject(Error('DevTools request failed'));
          else resolve(value);
        });
        socket.send(JSON.stringify({id, method, params}));
      });
    }
    async function page(expression) {
      const reply = await cdp('Runtime.evaluate', {expression, returnByValue:true});
      if (reply.exceptionDetails) throw Error('Ear page evaluation failed');
      return reply.result.value;
    }
    const q = JSON.stringify;
    const visible = selector => `!!document.querySelector(${q(selector)})?.getClientRects().length`;
    const status = (selector, text) => `(${visible(selector)} && document.querySelector(${q(selector)}).textContent.includes(${q(text)}))`;
    const sent = route => [...posts.values()].filter(post => post.route === route);
    async function expectPost(route, code) {
      await waitFor('browser POST response', () => sent(route).some(post => post.status === code));
      requireThat(sent(route).length === 1, 'browser sent duplicate POST');
    }
    async function click(selector) {
      const point = await page(`(() => {
        const element = document.querySelector(${q(selector)});
        if (!element || element.disabled) return null;
        element.scrollIntoView({block:'center', inline:'center'});
        const rect = element.getBoundingClientRect();
        const x = rect.x + rect.width / 2, y = rect.y + rect.height / 2;
        return element.contains(document.elementFromPoint(x,y)) ? {x,y} : null;
      })()`);
      requireThat(point, 'UI control not clickable: ' + selector);
      for (const type of ['mousePressed', 'mouseReleased']) {
        await cdp('Input.dispatchMouseEvent', {...point, type, button:'left', clickCount:1});
      }
    }
    async function fill(selector, text) {
      await click(selector);
      await cdp('Input.insertText', {text});
    }
    async function login(token, target) {
      const previous = await page('performance.timeOrigin');
      await cdp('Page.navigate', {url:origin + '/results/' + target});
      await waitFor('account sign-in form', () => page(`location.origin === ${q(origin)} &&
        performance.timeOrigin !== ${q(previous)} && document.readyState === 'complete' && location.search === '?view=settings&item=account' &&
        ${visible('#account-settings-panel #connect-form')}`));
      await fill('#token', token);
      await click('#connect-form button[type="submit"]');
    }
    await cdp('Page.enable');
    await cdp('Network.enable', {maxPostDataSize:1024});
    await cdp('Emulation.setTimezoneOverride', {timezoneId:'UTC'});
    commands = readline.createInterface({input:process.stdin, crlfDelay:Infinity});
    for await (const line of commands) {
      const {action, token, subject, text, peers, wav, start, offset, interval, base, model, key} = JSON.parse(line);
      let credential, receipt, feedbackId, initStatus;
      if (action === 'create') {
        await login(token, '?view=settings&item=managed-accounts');
        await waitFor('admin account list and create form', () => page(`${visible('#managed-create')} &&
          !document.querySelector('#managed-create-button').disabled &&
          [...document.querySelectorAll('[data-managed-subject]')].map(el => el.dataset.managedSubject).sort().join(',') === ${q(peers.slice().sort().join(','))}`));
        await fill('#managed-subject', subject);
        await click('#managed-create-button');
        await expectPost(accounts, 201);
        await waitFor('one-time credential', () => page(`${visible('#managed-issuance')} &&
          ${visible(`[data-managed-subject="${subject}"]`)} && /^[A-Za-z0-9_-]{43}$/.test(document.querySelector('#managed-credential').value)`));
        credential = await page(`document.querySelector('#managed-credential').value`);
        await click('#managed-dismiss');
        requireThat(await page(`!document.querySelector('#managed-credential').value && !localStorage.length && !sessionStorage.length && !document.cookie`), 'credential dismissal did not clear');
      } else if (action === 'directory_only') {
        await login(token, '?view=settings&item=account');
        await waitFor('account directory-only UI', () => page(`${status('#multiuser-subject', subject)} &&
          ${status('#managed-current-role', '普通账号')} && ${status('#managed-lane-status', '未配置个人数据环境')} &&
          !(${visible('#account-runtime-initialize')}) && !(${visible('#managed-create')})`));
        requireThat(sent(runtime).length === 0, 'browser submitted an unavailable initialization');
      } else if (action === 'uninitialized') {
        await login(token, '?view=settings&item=account');
        const conditions = [status('#multiuser-subject', subject),
          status('#account-runtime-status', '尚未初始化个人数据环境'),
          visible('#account-runtime-initialize'), `!document.querySelector('#account-runtime-initialize')?.disabled`];
        try {
          await waitFor('uninitialized account UI', () => page(conditions.join(' && ')));
        } catch (error) {
          const [identity, statusText, button, enabled, online] = await page(`[${conditions.join(',')},navigator.onLine]`);
          console.error('browser checks', {identity, statusText, button, enabled, online});
          throw error;
        }
        requireThat(sent(runtime).length === 0, 'initialization POST before click');
        requireThat(!await page(visible('#recording-extract')), 'browser exposed extraction before READY');
      } else if (action === 'initialize_any') {
        requireThat(sent(runtime).length === 0, 'initialization POST before click');
        await click('#account-runtime-initialize');
        await waitFor('browser initialization response', () => sent(runtime).some(post => post.status !== undefined));
        const attempts = sent(runtime);
        requireThat(attempts.length === 1 && [200, 202].includes(attempts[0].status), 'browser initialization POST count or status');
        initStatus = attempts[0].status;
      } else if (action === 'initialize') {
        await click('#account-runtime-initialize');
        await expectPost(runtime, 202);
        await waitFor('pending initialization UI', () => page(`${status('#account-runtime-status', '正在初始化个人数据环境')} &&
          !(${visible('#account-runtime-initialize')})`));
      } else if (action === 'ready' || action === 'login_ready') {
        if (action === 'login_ready') {
          // Signing in from the account route itself sends provisioned users home.
          await login(token, '?view=settings&item=application-modules');
          const accountLink = '#results-settings-nav a[href$="item=account"]';
          await waitFor('account settings navigation', () => page(`${visible(accountLink)} &&
            ${visible('[data-policy-module="activity_notes"] button')}`));
          await click(accountLink);
        }
        // A cold service needs to finish broker, database and process checks.
        // Observe the real poll cycle; never resubmit a pending initialization.
        try {
          await waitFor('ready initialization UI on the same login', () => page(`${status('#multiuser-subject', subject)} &&
            ${status('#account-runtime-status', '个人数据环境已就绪')} && !(${visible('#managed-lane-status')}) &&
            !(${visible('#account-runtime-initialize')})`), 35000);
        } catch (error) {
          const checks = await page(`[${status('#account-runtime-status', '正在初始化')},
            ${status('#account-runtime-status', '服务已报告就绪')}, ${visible('#managed-lane-status')}, navigator.onLine]`);
          console.error('browser pending, session unavailable, lane locked, online', checks);
          throw error;
        }
        requireThat(sent(runtime).length === (action === 'ready' ? 1 : 0), 'ready UI resubmitted initialization');
      } else if (action === 'personal_module' || action === 'personal_recording') {
        // Independent of a model provider: exercise the account's own durable switch.
        const [pane, id] = action === 'personal_recording'
          ? ['preprocessing-modules', 'recording_upload'] : ['application-modules', 'activity_notes'];
        const link = `#results-settings-nav a[href$="item=${pane}"]`;
        await waitFor('browser account module navigation', () => page(visible(link)));
        await click(link);
        const row = `[data-policy-module="${id}"]`;
        const toggle = row + ' button';
        await waitFor('browser private module switch', () => page(`${visible(toggle)} && !document.querySelector(${q(toggle)}).disabled`));
        requireThat(await page(status(row + ' dd', '已停用')), 'account inherited another switch');
        await click(toggle);
        await waitFor('browser saved private module switch', () => page(status(row + ' dd', '已启用')));
      } else if (action === 'configure') {
        const settings = id => `#results-settings-nav a[href$="item=${id}"]`;
        await waitFor('browser personal model settings', () => page(visible(settings('model-gateway'))));
        await click(settings('model-gateway'));
        await waitFor('browser personal model form', () => page(visible('#account-model-form')));
        requireThat(await page(`(() => {
          const select = document.querySelector('#account-model-base');
          select.value = ${q(base)};
          select.dispatchEvent(new Event('change'));
          return select.value === ${q(base)};
        })()`), 'browser could not select the approved base');
        await fill('#account-model-name', model);
        await fill('#account-model-key', key);
        await click('#account-model-save');
        await waitFor('browser saved personal profile', () => page(status('#account-model-status', '已保存')));
        for (const [pane, id] of [['preprocessing-modules','recording_upload'], ['application-modules','activity_notes']]) {
          await click(settings(pane));
          const row = `[data-policy-module="${id}"]`;
          await waitFor('browser module toggle', () => page(`${visible(row + ' button')} && !document.querySelector(${q(row + ' button')}).disabled`));
          await click(row + ' button');
          await waitFor('browser module enabled', () => page(status(row, '已启用')));
        }
      } else if (action === 'upload') {
        await waitFor('browser recording tab', () => page(visible('[data-module-view=recording]')));
        await click('[data-module-view=recording]');
        await waitFor('browser upload form', () => page(visible('#module-audio-form')));
        const {root:{nodeId:root}} = await cdp('DOM.getDocument');
        const {nodeId} = await cdp('DOM.querySelector', {nodeId:root, selector:'#module-audio-file'});
        await cdp('DOM.setFileInputFiles', {nodeId, files:[wav]});
        // Set the native datetime control without relying on Chromium's locale key order.
        requireThat(await page(`(() => {
          const input = document.querySelector('#module-audio-start');
          input.value = ${q(start)};
          return input.value === ${q(start)} && document.querySelector('#module-audio-file').files.length === 1;
        })()`), 'browser did not select WAV and capture time');
        await fill('#module-audio-offset', offset);
        requireThat(sent(uploads).length === 0 && sent(feedback).length === 0, 'browser wrote before upload click');
        await click('#module-audio-form button[type=submit]');
        await expectPost(uploads, 202);
        await waitFor('browser queued recording receipt', () => page(visible('#module-detail > p')));
        receipt = await page(`new URLSearchParams(location.search).get('receipt')`);
        requireThat(new RegExp('^' + uuid7 + '$').test(receipt) && !await page(visible('#recording-extract')),
          'browser exposed extraction before confirmed recording result');
      } else if (action === 'extract') {
        await click('#module-refresh');
        await waitFor('browser confirmed recording result', () => page(`${status('#module-detail', text)} &&
          ${status('#module-detail', '已确认入库的录音结果')} && ${status('#recording-extract', '提取笔记')}`));
        requireThat(sent(feedback).length === 0 && statusReads.length === 0, 'browser requested extraction before click');
        // Drop a real accepted HTTP response, not the request. The next click must
        // replay precisely the same envelope; it must not create another run.
        await cdp('Fetch.enable', {patterns:[{urlPattern:origin + feedback, requestStage:'Response'}]});
        await click('#recording-extract');
        await waitFor('browser accepted response before simulated loss', () => paused !== undefined);
        requireThat(paused.responseStatusCode === 202 && paused.request.method === 'POST', 'browser did not send extraction');
        await cdp('Fetch.failRequest', {requestId:paused.requestId, errorReason:'ConnectionReset'});
        await cdp('Fetch.disable');
        await waitFor('browser manual retry after unknown receipt', () => page(status('#recording-extract', '重试提交')));
        // Even the recording refresh must preserve the pending request in this view.
        await click('#module-refresh');
        await waitFor('browser refreshed recording and kept retry', () => page(status('#recording-extract', '重试提交')));
        requireThat(sent(feedback).length === 1 && statusReads.length === 0, 'browser retried extraction without a click');
        await click('#recording-extract');
        await waitFor('browser confirmed acceptance only', () => page(status('#recording-extraction-status', '已收件，尚未确认完成')));
        const attempts = sent(feedback);
        requireThat(attempts.length === 2 && attempts[0].body === attempts[1].body && attempts[1].status === 202,
          'browser did not replay the same extraction request');
        const body = JSON.parse(attempts[1].body);
        requireThat(new RegExp('^' + uuid7 + '$').test(body.request_id) && body.module === 'extraction' &&
          body.command.kind === 'extract' && body.command.interval.start === interval.start && body.command.interval.end === interval.end,
          'browser extraction did not use the published recording interval');
        requireThat(statusReads.length === 0, 'browser read extraction status before click');
        await click('#recording-extraction-refresh');
        await waitFor('browser pending status read', async () => statusReads.length === 1 && await page(`
          !document.querySelector('#recording-extraction-refresh').disabled && ${status('#recording-extraction-status', '已收件，尚未确认完成')}`));
        [feedbackId] = statusReads;
      } else if (action === 'extracted') {
        await click('#recording-extraction-refresh');
        await waitFor('browser confirmed extraction run', () => page(status('#recording-extraction-status', '提取运行已确认完成')));
        requireThat(statusReads.length === 2 && statusReads[0] === statusReads[1] && sent(feedback).length === 2 && sent(uploads).length === 1,
          'browser made unexpected recording or extraction requests');
      } else if (action === 'results') {
        await login(token, '?date=' + date);
        await waitFor('rendered activity and note', () => page(`${visible('#results-module-content')} &&
          document.querySelector('#results-module-content').innerText.includes(${q(`Activity: ${text}`)}) &&
          document.querySelector('#results-module-content').innerText.includes(${q(`Notes: ${text}`)})`));
        requireThat(await page(`!${q(peers)}.some(text => document.body.innerText.includes(text)) &&
          !document.querySelector('#token').value && !localStorage.length && !sessionStorage.length && !document.cookie`), 'wrong account data or persisted credential in results UI');
      } else {
        throw Error('unknown browser action');
      }
      process.stdout.write(JSON.stringify({ok:true, credential, receipt, feedbackId, initStatus}) + '\n');
    }
  } finally {
    commands?.close();
    process.stdin.pause();
    if (browser.pid && browser.exitCode === null && browser.signalCode === null) {
      // Ask Chrome to flush the profile before the caller removes its private directory.
      // A TERM during its final writes can leave the profile racing with test cleanup.
      const exited = once(browser, 'exit', {signal:AbortSignal.timeout(6000)});
      if (socket?.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({id: 2147483647, method:'Browser.close'}));
      } else browser.kill();
      try { await exited; } catch {
        if (browser.exitCode === null && browser.signalCode === null) {
          const killed = once(browser, 'exit', {signal:AbortSignal.timeout(3000)});
          browser.kill('SIGKILL');
          await killed;
        }
      }
    }
    socket?.close();
  }
}
main().catch(error => {
  // Only fixed driver stage labels are safe to send back.
  const message = /^(Chromium |account |admin |browser |credential |UI control |uninitialized |initialization |pending |ready |rendered |wrong account |DevTools |Ear page )/.test(error.message) ? error.message : 'Chromium driver failed';
  process.stderr.write(message + '\n');
  process.exitCode = 1;
});
