'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const boot = require('../../src/ear_api/static/module-center.js');

const endpoint = '/v1/module-center';
const libre = {id: 'librechat', category: 'preprocessing', enabled: false, revision: 2, state: 'stopped', pending: false};
const results = {id: 'results', category: 'application', enabled: true, revision: 8, state: 'running', pending: false};
const legacy_ear = {id: 'legacy_ear', category: 'preprocessing', enabled: true, revision: 5, state: 'manual', pending: false};
const recording = {id: 'recording_upload', category: 'preprocessing', enabled: false, revision: 3, state: 'stopped', pending: false};
for (const entry of [libre, results, legacy_ear, recording]) {
  Object.assign(entry, {name: `name:${entry.id}`, description: `description:${entry.id}`, version: null,
    frontend: entry === results ? {label: '打开', path: '/results/'} : null});
}
const list = (librechat = libre, app = results, upload) => ({modules: [app, librechat, legacy_ear, ...(upload ? [upload] : [])]});
const settle = () => new Promise(resolve => setImmediate(resolve));

function element() {
  const actions = {};
  const attrs = new Map();
  return {disabled: true, textContent: '', attrs, setAttribute: (k, v) => attrs.set(k, v),
    removeAttribute: k => attrs.delete(k), addEventListener: (event, callback) => { actions[event] = callback; },
    click() { if (!this.disabled) actions.click(); }};
}

function fixture() {
  const calls = [], timers = new Map(), events = {}, elements = {status: element(), refresh: element()};
  elements.modules = {append: el => { elements[el.id] = el; }};
  elements['module-template'] = {content: {firstElementChild: {cloneNode() {
    const parts = Object.fromEntries(['.toggle', '.module-status', '.module-message', '.module-title',
      '.category', '.description', '.module-frontend'].map(k => [k, element()]));
    return {...element(), querySelector: key => parts[key], button: parts['.toggle'],
      state: parts['.module-status'], message: parts['.module-message'], title: parts['.module-title'],
      link: parts['.module-frontend']};
  }}}};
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
  return Object.assign(Object.create(elements), {calls, timers, events, respond, tick});
}

test('loads the required rows without upload and sends revisioned, same-origin writes', async () => {
  const f = fixture();
  assert.equal(f.librechat, undefined);
  assert.equal(f.calls[0].path, endpoint);
  assert.equal(f.calls[0].options.method, 'GET');
  await f.respond(0, 200, list());
  assert.match(f.librechat.state.textContent, /已停用.*已停止/);
  assert.match(f.results.state.textContent, /已启用.*运行中/);
  assert.match(f.legacy_ear.state.textContent, /已启用.*可手动运行/);
  assert.equal(f.legacy_ear.button.disabled, false);
  assert.equal(f.recording_upload, undefined);
  assert.equal(f.results.title.textContent, results.name);
  assert.equal(f.results.link.attrs.get("href"), "/results/");
  assert.equal(f.librechat.link.hidden, true);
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

test('legacy_ear and configured upload have independent controls; absent upload loses its control and state', async () => {
  const f = fixture();
  await f.respond(0, 200, list(libre, results, recording));
  const upload = f.recording_upload;
  assert.equal(upload.hidden, false);
  assert.match(upload.state.textContent, /已停用.*已停止/);
  assert.equal(upload.button.textContent, '启用');
  assert.equal(f.legacy_ear.button.textContent, '停用');
  f.legacy_ear.button.click();
  assert.equal(f.legacy_ear.button.disabled, true);
  assert.equal(upload.button.disabled, false);
  upload.button.click();
  for (const [i, item] of [[1, legacy_ear], [2, recording]]) {
    assert.equal(f.calls[i].path, `${endpoint}/${item.id}`);
    assert.equal(f.calls[i].options.method, 'PUT');
    assert.deepEqual(JSON.parse(f.calls[i].options.body), {enabled: !item.enabled, expected_revision: item.revision});
  }
  await f.respond(2, 200, {...recording, enabled: true, revision: 4, state: 'running'});
  assert.equal(f.legacy_ear.button.textContent, '正在提交…');
  assert.equal(upload.button.textContent, '停用');
  await f.respond(1, 200, {...legacy_ear, enabled: false, revision: 6, state: 'stopped'});
  assert.equal(f.legacy_ear.button.textContent, '启用');
  assert.equal(upload.button.textContent, '停用');
  assert.equal(f.results.button.textContent, '停用');
  assert.equal(f.librechat.button.textContent, '启用');
  f.refresh.click();
  await f.respond(3, 200, {modules: [libre, results, {...legacy_ear, enabled: false, revision: 6, state: 'stopped'}]});
  assert.equal(upload.hidden, true);
  assert.equal(upload.state.textContent, '尚未读取');
  assert.equal(upload.message.textContent, '');
  assert.equal(upload.button.disabled, true);
  upload.button.click();
  assert.equal(f.calls.length, 4);
  assert.equal(f.legacy_ear.button.textContent, '启用');
  assert.equal(f.legacy_ear.button.disabled, false);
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

test('rejects malformed, duplicate and off-origin manifest rows without enabling writes', async () => {
  for (const modules of [[], [libre, results, results],
    [libre, {...results, revision: 2 ** 53}], [libre, {...results, category: 'core'}],
    [libre, {...results, frontend: {label: 'bad', path: '//other.invalid/'}}],
    [libre, {...results, frontend: {label: 'bad', path: '/%2fexternal/'}}]]) {
    const f = fixture();
    await f.respond(0, 200, {modules});
    assert.match(f.status.textContent, /无法读取模块状态/);
    assert.equal(f.librechat, undefined);
    assert.equal(f.results, undefined);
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

test('a same-origin-looking arbitrary manifest path is not a frontend destination', async () => {
  const f = fixture();
  await f.respond(0, 200, {modules:[{...results,frontend:{label:'invalid',path:'/not-bundled/'}},
    {...recording,enabled:true,frontend:{label:'invalid',path:'/workspace/',view_id:'recording'}},
    {...libre,enabled:true,frontend:{label:'invalid',path:'/results/'}}]});
  assert.equal(f.results.link.hidden, true);
  assert.equal(f.recording_upload.link.hidden, true);
  assert.equal(f.librechat.link.hidden, true);
});
