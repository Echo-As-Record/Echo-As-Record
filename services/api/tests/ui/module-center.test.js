'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const boot = require('../../src/ear_api/static/module-center.js');

const endpoint = '/v1/module-center';
const libre = {id: 'librechat', category: 'preprocessing', enabled: false, revision: 2, state: 'stopped', pending: false};
const results = {id: 'results', category: 'application', enabled: true, revision: 8, state: 'running', pending: false};
const list = (librechat = libre, app = results) => ({modules: [app, librechat]});
const settle = () => new Promise(resolve => setImmediate(resolve));

function element() {
  const actions = {};
  return {disabled: true, textContent: '', addEventListener: (event, callback) => { actions[event] = callback; },
    click() { if (!this.disabled) actions.click(); }};
}

function fixture() {
  const calls = [], timers = new Map(), events = {}, elements = {status: element(), refresh: element()};
  for (const id of ['librechat', 'results']) {
    const parts = {'.toggle': element(), '.module-status': element(), '.module-message': element()};
    elements[id] = {querySelector: key => parts[key], button: parts['.toggle'], state: parts['.module-status'], message: parts['.module-message']};
  }
  boot({document: {getElementById: id => elements[id]},
    fetch: (path, options) => new Promise((resolve, reject) => {
      calls.push({path, options, reject, respond: (status, body) => resolve({status, ok: status >= 200 && status < 300, json: async () => body})});
    }),
    setTimeout: fn => { const key = Symbol(); timers.set(key, fn); return key; },
    clearTimeout: key => timers.delete(key), addEventListener: (event, fn) => { events[event] = fn; }
  });
  async function respond(i, status, body) { calls[i].respond(status, body); await settle(); }
  function tick() {
    assert.equal(timers.size, 1);
    const [key, fn] = [...timers][0]; timers.delete(key); fn();
  }
  return {...elements, calls, timers, events, respond, tick};
}

test('loads exactly two rows and sends one revisioned, same-origin write per clicked module', async () => {
  const f = fixture();
  assert.equal(f.librechat.button.disabled, true);
  assert.equal(f.results.button.disabled, true);
  assert.equal(f.calls[0].path, endpoint);
  assert.equal(f.calls[0].options.method, 'GET');
  await f.respond(0, 200, list());
  assert.match(f.librechat.state.textContent, /已停用.*已停止/);
  assert.match(f.results.state.textContent, /已启用.*运行中/);
  f.librechat.button.click();
  assert.equal(f.librechat.button.disabled, true);
  assert.equal(f.results.button.disabled, false);
  f.librechat.button.click();
  assert.equal(f.calls.length, 2);
  f.results.button.click();
  for (const [i, row, next] of [[1, libre, true], [2, results, false]]) {
    const {path, options} = f.calls[i];
    assert.equal(path, `${endpoint}/${row.id}`);
    assert.equal(options.method, 'PUT');
    assert.equal(options.mode, 'same-origin');
    assert.equal(options.redirect, 'error');
    assert.deepEqual(options.headers, {Accept: 'application/json', 'Content-Type': 'application/json'});
    assert.deepEqual(JSON.parse(options.body), {enabled: next, expected_revision: row.revision});
  }
  const starting = {...libre, enabled: true, revision: 3, state: 'starting', pending: true};
  await f.respond(1, 202, starting);
  assert.match(f.librechat.state.textContent, /已启用.*正在启动.*等待生效/);
  assert.equal(f.librechat.button.disabled, true);
  f.tick();
  assert.equal(f.calls[3].options.method, 'GET');
  await f.respond(2, 200, {...results, enabled: false, revision: 9, state: 'stopped'});
  await f.respond(3, 200, list({...starting, pending: false, state: 'running'}));
  assert.match(f.librechat.state.textContent, /已启用.*运行中/);
  assert.match(f.results.state.textContent, /已停用.*已停止/);
  assert.equal(f.librechat.button.disabled, false);
  assert.equal(f.timers.size, 0);
});

test('409 refreshes automatically, does not write again, and uses the refreshed revision only on another click', async () => {
  const f = fixture();
  await f.respond(0, 200, list());
  f.results.button.click();
  await f.respond(1, 409, {});
  assert.match(f.results.message.textContent, /已变化.*正在刷新/);
  assert.equal(f.results.button.disabled, true);
  assert.equal(f.librechat.button.disabled, false);
  assert.equal(f.calls[2].options.method, 'GET');
  await f.respond(2, 200, list(libre, {...results, enabled: false, revision: 9, state: 'stopped'}));
  assert.match(f.results.message.textContent, /已刷新状态/);
  assert.equal(f.results.button.textContent, '启用');
  assert.equal(f.calls.length, 3);
  f.results.button.click();
  assert.deepEqual(JSON.parse(f.calls[3].options.body), {enabled: true, expected_revision: 9});
});

test('uncertain network or bad success response never replays the action; requires fresh read', async () => {
  for (const malformedResponse of [false, true]) {
    const f = fixture();
    await f.respond(0, 200, list());
    f.librechat.button.click();
    if (malformedResponse) await f.respond(1, 200, {...libre, revision: 3});
    else { f.calls[1].reject(Error('synthetic network failure')); await settle(); }
    assert.match(f.librechat.message.textContent, /无法确认.*不会自动重试.*先刷新/);
    assert.equal(f.librechat.button.disabled, true);
    assert.equal(f.results.button.disabled, false);
    assert.equal(f.calls.length, 2);
    assert.equal(f.timers.size, 0);
    f.refresh.click();
    assert.equal(f.calls[2].options.method, 'GET');
    await f.respond(2, 200, list({...libre, enabled: true, revision: 3, state: 'running'}));
    assert.equal(f.librechat.button.textContent, '停用');
    assert.equal(f.librechat.button.disabled, false);
  }
});

test('rejects incomplete, duplicate, unsafe-revision, and wrong-category snapshots without enabling writes', async () => {
  for (const modules of [[libre], [libre, libre], [libre, results, results],
    [libre, {...results, revision: 2 ** 53}], [libre, {...results, category: libre.category}]]) {
    const f = fixture();
    await f.respond(0, 200, {modules});
    assert.match(f.status.textContent, /无法读取模块状态/);
    assert.equal(f.librechat.button.disabled, true);
    assert.equal(f.results.button.disabled, true);
    assert.equal(f.refresh.disabled, false);
  }
});

test('a pending poll stops on a read failure; manual refresh can recover', async () => {
  const f = fixture();
  await f.respond(0, 200, list(libre, {...results, pending: true, state: 'stopping'}));
  assert.match(f.results.state.textContent, /正在停止/);
  assert.equal(f.results.button.disabled, true);
  f.tick();
  await f.respond(1, 503, {});
  assert.match(f.status.textContent, /无法读取/);
  assert.match(f.results.state.textContent, /上次读取/);
  assert.equal(f.timers.size, 0);
  f.refresh.click();
  await f.respond(2, 200, list(libre, {...results, state: 'failed'}));
  assert.match(f.results.state.textContent, /失败/);
  assert.equal(f.results.button.disabled, false);
});
