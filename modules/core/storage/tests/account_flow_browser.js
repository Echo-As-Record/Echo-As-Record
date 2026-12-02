/* Read-only Chromium acceptance against the disposable, fully wired Ear fixture. */
'use strict';
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const fs = require('node:fs/promises');
const path = require('node:path');
const {setTimeout: sleep} = require('node:timers/promises');

async function waitFor(label, check) {
  const deadline = Date.now() + 8500;
  do { if (await check()) return; await sleep(60); } while (Date.now() < deadline);
  throw Error(`${label} was not observed`);
}

async function main() {
  const [chrome, profile, origin, date] = process.argv.slice(2);
  assert.match(origin, /^http:\/\/127\.0\.0\.1:[0-9]+$/);
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const accounts = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  assert.equal(accounts.length, 2);
  const browser = spawn(chrome, [
    '--headless', '--no-sandbox', '--disable-gpu', '--no-first-run',
    '--disable-background-networking', '--disable-extensions',
    '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
    `--user-data-dir=${profile}`, 'about:blank',
  ], {stdio:'ignore'});
  browser.on('error', () => {});
  let socket;
  try {
    let port;
    await waitFor('Chromium DevTools startup', async () => {
      try { [port] = (await fs.readFile(path.join(profile,'DevToolsActivePort'),'utf8')).split('\n'); }
      catch (error) { if (error.code !== 'ENOENT') throw error; }
      return /^[0-9]+$/.test(port);
    });
    const tabs = await (await fetch(`http://127.0.0.1:${port}/json/list`, {signal:AbortSignal.timeout(3000)})).json();
    socket = new WebSocket(tabs.find(t => t.type === 'page').webSocketDebuggerUrl);
    socket.addEventListener('error', () => {});
    await once(socket,'open',{signal:AbortSignal.timeout(3000)});
    const pending = new Map();
    let next = 0;
    socket.addEventListener('message', e => {
      const {id, result, error} = JSON.parse(e.data);
      pending.get(id)?.(error ? null : result);
    });
    function cdp(method, params = {}) {
      const id = ++next;
      return new Promise((resolve, reject) => {
        const deadline = setTimeout(() => { pending.delete(id); reject(Error('DevTools timeout')); },3500);
        pending.set(id, value => {
          clearTimeout(deadline); pending.delete(id);
          if (value === null) reject(Error('DevTools request failed'));
          else resolve(value);
        });
        socket.send(JSON.stringify({id, method, params}));
      });
    }
    async function page(expression) {
      const result = await cdp('Runtime.evaluate',{expression,returnByValue:true});
      if (result.exceptionDetails) throw Error('Ear page script failed');
      return result.result.value;
    }
    await cdp('Page.enable');
    await cdp('Emulation.setTimezoneOverride',{timezoneId:'UTC'});
    for (const [i, {token, text, views}] of accounts.entries()) {
      await cdp('Page.navigate',{url:`${origin}/results/?date=${date}`});
      // Production sign-in lives in the Account settings panel, inside the board.
      await waitFor('account sign-in', () => page(`location.origin===${JSON.stringify(origin)} &&
        location.search === '?view=settings&item=account' &&
        !!document.querySelector('#account-settings-panel #connect-form')?.getClientRects().length`));
      await page(`document.getElementById('token').value=${JSON.stringify(token)};
        document.getElementById('connect-form').requestSubmit(); true;`);
      await waitFor('extracted note and activity', () => page(`!document.getElementById('board').hidden &&
        document.body.innerText.includes(${JSON.stringify(`Activity: ${text}`)}) &&
        document.body.innerText.includes(${JSON.stringify(`Notes: ${text}`)})`));
      assert.deepEqual(await page(`Array.from(document.querySelectorAll('[data-module-view]'),
        tab => tab.dataset.moduleView).sort()`), views);
      assert.equal(await page(`!document.body.textContent.includes(${JSON.stringify(accounts[1-i].text)}) &&
        !document.getElementById('token').value && !localStorage.length && !sessionStorage.length && !document.cookie`), true);
    }
  } finally {
    socket?.close();
    if (browser.pid && browser.exitCode === null && browser.signalCode === null) {
      const exited = once(browser,'exit',{signal:AbortSignal.timeout(2500)});
      browser.kill();
      await exited;
    }
  }
}
main().catch(error => {
  // Never include input tokens, HTTP bodies, or DevTools request payloads in output.
  process.stderr.write(`${error instanceof assert.AssertionError ? 'Browser isolation assertion failed' : error.message}\n`);
  process.exitCode = 1;
});
