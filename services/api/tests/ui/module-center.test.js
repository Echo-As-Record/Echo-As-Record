'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const boot = require('../../src/ear_api/static/module-center.js');
const settings = require('../../src/ear_api/static/results-settings.js');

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
  const actions = {}, attrs = new Map();
  return {disabled: true, textContent: '', attrs, children: [], dataset: {},
    setAttribute: (k, v) => attrs.set(k, v), removeAttribute: k => attrs.delete(k),
    addEventListener: (event, callback) => { actions[event] = callback; },
    fire: (kind, event) => actions[kind]?.(event),
    click() { if (!this.disabled) actions.click(); },
    get childElementCount() { return this.children.length; },
    append(...children) { for (const child of children) { this.children.push(child); child.parentNode = this; } },
    remove() {
      if (!this.parentNode) return;
      this.parentNode.children = this.parentNode.children.filter(child => child !== this);
      this.parentNode = null;
    }};
}

function fixture(category, navigate) {
  const calls = [], timers = new Map(), events = {}, elements = {status: element(), refresh: element()};
  elements.modules = {append: el => { elements[el.attrs.get('data-module-id')] = el; }};
  elements['module-template'] = {content: {firstElementChild: {cloneNode() {
    const parts = Object.fromEntries(['.toggle', '.controls', '.module-status', '.module-message', '.module-title',
      '.category', '.description', '.module-version', '.module-frontend'].map(k => [k, element()]));
    parts['.controls'].append(parts['.module-status'], parts['.toggle']);
    return {...element(), querySelector: key => key !== '.toggle' || parts[key].parentNode ? parts[key] : null,
      button: parts['.toggle'], state: parts['.module-status'], message: parts['.module-message'], title: parts['.module-title'],
      version: parts['.module-version'], link: parts['.module-frontend']};
  }}}};
  const panel = {append() {}, querySelector: key => elements[key.split('"')[1]]};
  const controller = boot({document: {createElement: element},
    fetch: (path, options) => new Promise((resolve, reject) => {
      calls.push({path, options, reject, respond: (status, body) => resolve({status, ok: status >= 200 && status < 300, json: async () => body})});
    }),
    setTimeout: fn => { const key = Symbol(); timers.set(key, fn); return key; },
    clearTimeout: key => timers.delete(key), addEventListener: (event, fn) => { events[event] = fn; }
  }, panel, category, navigate);
  async function respond(i, status, body) { calls[i].respond(status, body); await settle(); }
  function tick() {
    assert.equal(timers.size, 1);
    const [key, fn] = [...timers][0]; timers.delete(key); fn();
  }
  return Object.assign(Object.create(elements), {calls, timers, events, respond, tick, controller});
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

test('rejects malformed or duplicate manifest rows without enabling writes', async () => {
  for (const modules of [[libre, results, results], [libre, {...results, id: 'unsafe/path'}],
    [libre, {...results, revision: 2 ** 53}], [libre, {...results, category: 'core'}],
    [libre, {...results, manageable: false}], [libre, {...results, manageable: 'true'}]]) {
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

test('separate management views filter by API category and can be empty independently', async () => {
  const ingest = {...libre, id: 'audio_processor_v2', manageable: true};
  // Neither a known ID nor a fixed manifest count is needed to manage a controlled entry.
  const app = {...results, id: 'audio_reports', manageable: true};
  const modules = [ingest, app, ...Array.from({length: 40}, (_, i) => ({...ingest, id: `processor_${i}`}))];
  const pre = fixture('preprocessing');
  const apps = fixture('application');
  await pre.respond(0, 200, {modules});
  await apps.respond(0, 200, {modules});
  assert.ok(pre.audio_processor_v2 && pre.processor_39);
  assert.equal(apps.audio_processor_v2, undefined);
  assert.ok(apps.audio_reports);
  assert.equal(pre.audio_reports, undefined);
  assert.equal(pre.audio_processor_v2.querySelector('.toggle').disabled, false);
  pre.audio_processor_v2.button.click();
  assert.equal(pre.calls[1].path, '/v1/module-center/audio_processor_v2');
  assert.equal(apps.calls.length, 1);
  assert.equal(apps.audio_reports.button.disabled, false);
  await pre.respond(1, 200, {...ingest, enabled: true, state: 'running', revision: 3});
  apps.refresh.click();
  await apps.respond(1, 200, {modules: [ingest]});
  assert.equal(apps.audio_reports.hidden, true);
  assert.equal(apps.status.textContent, '此部署没有已安装的应用。');
  assert.match(pre.status.textContent, /已读取模块状态/);
  pre.refresh.click();
  await pre.respond(2, 200, {modules: []});
  assert.equal(pre.status.textContent, '此部署没有已安装的预处理模块。');
  assert.equal(pre.audio_processor_v2.hidden, true);
});

test('installed manifests without controllers expose metadata but no toggle', async () => {
  const installed = {...results, id: 'reports_v2', name: '新报表', version: '1.2',
    enabled: null, revision: null, state: 'unknown', pending: false, manageable: false,
    frontend: {label: '进入新报表', path: '/new-report/'}};
  const f = fixture('application');
  await f.respond(0, 200, {modules: [results, installed]});
  assert.equal(f.reports_v2.title.textContent, '新报表');
  assert.equal(f.reports_v2.version.textContent, '版本：1.2');
  assert.match(f.reports_v2.state.textContent, /未接入启停管理.*运行状态：未知/);
  assert.equal(f.reports_v2.querySelector('.toggle'), null);
  assert.equal(f.reports_v2.link.attrs.get('href'), '/new-report/');
  f.reports_v2.button.click();
  assert.equal(f.calls.length, 1);
  assert.equal(f.results.button.disabled, false);
  f.refresh.click();
  await f.respond(1, 200, {modules: [{...results, id: installed.id, manageable: true}]});
  assert.equal(f.reports_v2.querySelector('.toggle').disabled, false);
  f.refresh.click();
  await f.respond(2, 200, {modules: [installed]});
  assert.equal(f.reports_v2.querySelector('.toggle'), null);
});

test('links use safe paths or asset-backed view IDs independently of module IDs', async () => {
  const next = {...results, id: 'reports_custom', frontend: {label: '报表', path: '/reports-preview/',
    view_id: 'reports-overview', assets: ['report-view.js']}};
  const navigations = [];
  const apps = fixture('application', (...args) => navigations.push(args));
  const recovery = fixture();
  const invalid = ['//other.invalid/', '/%2fexternal/', '/one/two/', '/one/?a=x', '/one/#anchor',
    '/one/\n', '/one/\\other.invalid', 'https://other.invalid/', '/..//'];
  const directories = invalid.map((path, i) => ({...next, id: `invalid_${i}`, frontend: {label: 'ignored', path}}));
  const modules = [next, {...next, id: 'no_assets', frontend: {...next.frontend, assets: []}},
    {...next, id: 'invalid_view', frontend: {...next.frontend, view_id: 'bad&view=timeline', path: null}}, ...directories];
  await apps.respond(0, 200, {modules});
  await recovery.respond(0, 200, {modules});
  assert.equal(apps.reports_custom.link.attrs.get('href'), '/results/?view=module&item=reports-overview');
  assert.equal(recovery.reports_custom.link.attrs.get('href'), '/reports-preview/');
  let clicks = 0;
  apps.reports_custom.link.fire('click', {button: 0, ctrlKey: true, preventDefault: () => ++clicks});
  apps.reports_custom.link.fire('click', {button: 0, preventDefault: () => ++clicks});
  assert.equal(clicks, 1);
  assert.deepEqual(navigations, [['reports-overview', null]]);
  assert.equal(apps.no_assets.link.attrs.get('href'), '/reports-preview/');
  for (const id of ['invalid_view', ...directories.map(row => row.id)]) {
    assert.equal(apps[id].link.hidden, true);
    assert.equal(apps[id].link.attrs.has('href'), false);
    assert.equal(recovery[id].link.attrs.has('href'), false);
  }
});

test('settings links preserve context, default to core, and resolve the old item to preprocessing only', async () => {
  const ids = ['model-gateway', 'preprocessing-modules', 'application-modules', 'future-settings'];
  const panels = ids.map(settingId => ({...element(), dataset: {settingId}, hidden: true}));
  const elements = Object.fromEntries(['results-settings-nav', 'results-settings-nav-status', 'results-settings-empty',
    'results-list-head', 'week-pages', 'results-list-footer', 'results-feed', 'results-settings-menu',
    'results-settings-content', 'source-filters', 'reader'].map(id => [id, element()]));
  const calls = [], nav = [], lifecycle = [];
  const mount = (panel, category) => {
    lifecycle.push(['mount', panel.dataset.settingId, category]);
    return {show: () => lifecycle.push(['show', category]), hide: () => lifecycle.push(['hide', category])};
  };
  const win = {document: {getElementById: id => elements[id], querySelectorAll: () => panels, createElement: element},
    EarModuleCenter: mount, EarModelSettings: mount, fetch: async (path, options) => {
      calls.push([path, options.method, options.credentials]);
      return {ok: true, json: async () => ({groups: [
        {id: 'elsewhere', label: '其他', items: [{id: 'application-modules', label: '应用管理'}]},
        {id: 'core', label: '核心', items: [{id: 'model-gateway', label: '大模型调用'},
          {id: 'preprocessing-modules', label: '预处理模块管理'}, {id: 'future-settings', label: '未接入设置'}]}
      ]})};
    }};
  const controller = settings(win, id => nav.push(id));
  const query = '?view=settings&date=2026-11-28&from=timeline&source=librechat';
  controller.show(null, query);
  await settle();
  assert.deepEqual(calls, [['/v1/settings/navigation', 'GET', 'omit']]);
  const [other, core] = elements['results-settings-nav'].children;
  assert.equal(core.dataset.settingsGroup, 'core');
  const [model, pre] = core.children[1].children.map(li => li.children[0]);
  const app = other.children[1].children[0].children[0];
  assert.equal(core.children[1].children.length, 2);
  assert.equal(model.textContent, '大模型调用');
  assert.equal(model.attrs.get('aria-current'), 'page');
  assert.equal(pre.href, '/results/' + query + '&item=preprocessing-modules');
  assert.equal(app.href, '/results/' + query + '&item=application-modules');
  pre.fire('click', {button: 0, preventDefault() {}});
  assert.deepEqual(nav, ['preprocessing-modules']);
  controller.show('module-center', query + '&item=module-center');
  assert.equal(pre.attrs.get('aria-current'), 'page');
  assert.equal(pre.href, '/results/' + query + '&item=preprocessing-modules');
  controller.show('application-modules', query);
  assert.equal(app.attrs.get('aria-current'), 'page');
  assert.deepEqual(panels.map(panel => panel.hidden), [true, true, false, true]);
  controller.show('preprocessing-modules', query);
  assert.deepEqual(lifecycle, [['mount', 'model-gateway', undefined], ['hide', undefined],
    ['mount', 'preprocessing-modules', 'preprocessing'], ['hide', 'preprocessing'],
    ['mount', 'application-modules', 'application'], ['hide', 'application'], ['show', 'preprocessing']]);
});
