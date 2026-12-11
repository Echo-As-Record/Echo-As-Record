/* Private stdin/stdout for accept_devices.py. No DevTools port or public DNS. */
'use strict';
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const http = require('node:http');
const readline = require('node:readline');
const {setTimeout: sleep} = require('node:timers/promises');
const [chrome, profile, port] = process.argv.slice(2);
const site = 'https://ear.example.test';
let stage = 'Chromium', lastDeviceStatus;

// Chromium sees the configured HTTPS site. Forward only its real requests to the
// loopback release; preserve browser Origin (including absence) and prohibit redirects
// off-site. No mocked routes, JavaScript fetch calls or synthesized API responses.
async function bridge(cdp, {requestId, request}) {
  const url = new URL(request.url);
  if (url.origin !== site) {
    return cdp('Fetch.failRequest', {requestId, errorReason:'BlockedByClient'});
  }
  const headers = {host:url.host};
  for (const [name, value] of Object.entries(request.headers)) {
    if (/^(accept|authorization|content-type|origin|sec-fetch-site)$/i.test(name)) headers[name] = value;
  }
  const body = Buffer.from(request.postData ?? '');
  if (body.length) headers['Content-Length'] = body.length;
  const req = http.request({hostname:'127.0.0.1', port, agent:false,
    method:request.method, path:url.pathname + url.search, headers, signal:AbortSignal.timeout(12000)});
  const result = once(req, 'response');
  req.end(body);
  const [res] = await result;
  if (/^\/v1\/(admin\/device-exchange|devices)\b/.test(url.pathname)) lastDeviceStatus = res.statusCode;
  const chunks = [];
  for await (const chunk of res) chunks.push(chunk);
  const responseHeaders = Object.entries(res.headers)
    .filter(([name]) => !['connection','transfer-encoding','keep-alive'].includes(name))
    .map(([name, value]) => ({name, value:String(value)}));
  await cdp('Fetch.fulfillRequest', {requestId, responseCode:res.statusCode, responseHeaders,
    body:Buffer.concat(chunks).toString('base64')});
}

async function main() {
  const browser = spawn(chrome, ['--headless','--no-sandbox','--disable-gpu','--no-first-run',
    '--window-size=1400,950','--disable-background-networking','--disable-extensions',
    '--no-proxy-server','--host-resolver-rules=MAP * ~NOTFOUND','--remote-debugging-pipe',
    '--user-data-dir=' + profile,'about:blank'], {stdio:['ignore','ignore','ignore','pipe','pipe']});
  let seq = 0, sessionId, dialog = false, failed = false;
  const pending = new Map();
  function cdp(method, params = {}, session = sessionId) {
    const id = ++seq;
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {pending.delete(id); reject(Error());}, 5000);
      pending.set(id, reply => {
        clearTimeout(timeout); pending.delete(id);
        if (reply.error) reject(reply.error); else resolve(reply.result);
      });
      browser.stdio[3].write(JSON.stringify({id, sessionId:session, method, params}) + '\0');
    });
  }
  let buffer = '';
  browser.stdio[4].setEncoding('utf8').on('data', data => {
    const messages = (buffer + data).split('\0');
    buffer = messages.pop();
    for (const message of messages) {
      const reply = JSON.parse(message);
      pending.get(reply.id)?.(reply);
      if (reply.method === 'Fetch.requestPaused') bridge(cdp, reply.params).catch(error => {
        // Panel navigation aborts in-flight background reads; never forgive a failed write.
        if (reply.params.request.method !== 'GET' || !/invalid interceptionid/i.test(error.message)) failed = true;
      });
      if (reply.method === 'Page.javascriptDialogOpening') {
        const accept = dialog && reply.params.type === 'confirm';
        if (!accept) failed = true;
        dialog = false;
        cdp('Page.handleJavaScriptDialog', {accept}).catch(() => {failed = true;});
      }
    }
  });
  const q = JSON.stringify;
  async function page(expression) {
    const response = await cdp('Runtime.evaluate', {expression, returnByValue:true});
    if (failed || response.exceptionDetails) throw Error();
    return response.result.value;
  }
  async function wait(label, check, timeout = 15000) {
    stage = label;
    const end = Date.now() + timeout;
    do {
      if (await check()) return;
      await sleep(100);
    } while (Date.now() < end);
    throw Error();
  }
  const el = selector => `document.querySelector(${q(selector)})`;
  const visible = selector => `!!${el(selector)}?.getClientRects().length`;
  const text = (selector, value) => `(${visible(selector)} && ${el(selector)}.textContent.includes(${q(value)}))`;
  async function click(selector, confirm = false) {
    let point;
    await wait(selector, async () => {
      point = await page(`(() => {
        const e = ${el(selector)};
        if (!e || e.disabled) return;
        e.scrollIntoView({block:'center', inline:'center'});
        const box = e.getBoundingClientRect(), x = box.x + box.width/2, y = box.y + box.height/2;
        if (e.contains(document.elementFromPoint(x,y))) return {x,y};
      })()`);
      return point;
    });
    dialog = confirm;
    for (const type of ['mousePressed','mouseReleased']) {
      await cdp('Input.dispatchMouseEvent', {...point, type, button:'left', clickCount:1});
    }
    if (dialog) await wait('confirmation', () => !dialog);
  }
  async function login(token, admin, openDevices = true) {
    const previous = await page('performance.timeOrigin');
    const item = admin ? 'managed-accounts' : openDevices ? 'application-modules' : 'client-support';
    await cdp('Page.navigate', {url:site + '/results/?view=settings&item=' + item});
    await wait('login', () => page(`location.origin === ${q(site)} && document.readyState === 'complete' &&
      performance.timeOrigin !== ${previous} && ${visible('#account-settings-panel #connect-form')}`));
    await click('#token');
    await cdp('Input.insertText', {text:token});
    await click('#connect-form button[type=submit]');
    const loaded = admin ? '#managed-create' : '[data-policy-module="activity_notes"] button';
    await wait('settings after login', () => page(visible(loaded)));
    if (openDevices) await click(admin ? '#device-exchange-link' : '#my-devices-link');
  }
  async function lifecycle(action) {
    if (action !== 'running') await click('#exchange-' + action, action !== 'enable');
    const enabled = action !== 'disable';
    const expected = enabled ? '宿主已确认此版本的模块启动' : '宿主已确认模块停用';
    // The main Web server can return before Device Exchange has re-opened its
    // socket after a native restart. Refresh reads only; never retry a write.
    await wait('host acknowledgment and live device settings', async () => {
      if (await page(`${el('#exchange-refresh')}.disabled`)) return false;
      if (await page(text('#exchange-lifecycle-status', expected)) &&
          (!enabled || await page(visible('#exchange-content')))) return true;
      await sleep(350);
      await click('#exchange-refresh');
      return false;
    }, 25000);
    if (!enabled) return;
    if (!await page(`${text('#exchange-origin', site)} && ${text('#exchange-public', site)} &&
        ${el('#exchange-pairing')}.checked && ${el('#exchange-mode')}.value === 'off' &&
        !${visible('#exchange-warning')}`)) throw Error();
    await click('#exchange-check');
    await wait('running without relay', () => page(`${text('#exchange-report','设备交换服务：正在运行')} &&
      ${text('#exchange-report','未使用中继')}`));
  }
  const empty = () => page(`${text('#my-devices-status','尚未配对设备')} && !${el('#my-devices-list')}.childElementCount`);
  let commands;
  try {
    const target = (await cdp('Target.getTargets')).targetInfos.find(t => t.type === 'page');
    ({sessionId} = await cdp('Target.attachToTarget', {targetId:target.targetId, flatten:true}));
    await cdp('Page.enable');
    await cdp('Fetch.enable', {patterns:[{urlPattern:'*', requestStage:'Request'}]});
    commands = readline.createInterface({input:process.stdin, crlfDelay:Infinity});
    for await (const line of commands) {
      const {action, token, receipts, dispatched} = JSON.parse(line);
      let link;
      if (['enable','disable','restart','running'].includes(action)) {
        await login(token, true);
        await lifecycle(action);
      } else if (action === 'materials') {
        await login(token, false, false);
        await click('[data-policy-module="raw_materials"] button[aria-label="启用：收件记录"]');
        await click('[data-module-view="raw-materials"]');
        await wait('original SDK receipts in application', () => page(`(() => {
          const rows = Array.from(document.querySelectorAll('.raw-materials ol li'), e => e.textContent);
          return rows.length === 2 && rows[0].includes('已归档') && rows[1].includes(${q(dispatched ? '已分派' : '已接收')}) &&
            ${q(receipts)}.every((id, i) => rows[i].includes(id));
        })()`));
      } else if (action === 'invite') {
        await login(token, false);
        await wait('empty devices', empty);
        await click('#my-devices-add');
        await wait('invitation QR and code', () => page(`${visible('#my-devices-qr')} && ${visible('#my-devices-code')}`));
        link = await page(`${el('#my-devices-code')}.value`);
      } else if (action === 'listed' || action === 'revoke') {
        await login(token, false);
        await wait('paired device', () => page(`${text('#my-devices-list li','Synthetic phone')} &&
          ${el('#my-devices-list')}.childElementCount === 1`));
        if (action === 'revoke') {
          await click('#my-devices-list li button', true);
          await wait('revocation', () => page(text('#my-devices-status','设备已撤销')));
          await click('#my-devices-refresh');
          await wait('refreshed empty devices', empty);
        }
      } else throw Error();
      process.stdout.write(JSON.stringify({ok:true, link}) + '\n');
    }
  } finally {
    commands?.close(); process.stdin.pause();
    if (browser.exitCode === null && browser.signalCode === null) {
      const exited = once(browser, 'exit', {signal:AbortSignal.timeout(5000)});
      browser.stdio[3].write(JSON.stringify({id:++seq, method:'Browser.close'}) + '\0');
      try { await exited; } catch { browser.kill('SIGKILL'); }
    }
  }
}
main().catch(() => {
  console.error('Device WebUI failed at', stage, 'last device HTTP status', lastDeviceStatus);
  process.exitCode = 1;
});
function fail() { console.error('Device driver failed at', stage); process.exit(1); }
process.on('uncaughtException', fail);
process.on('unhandledRejection', fail);
