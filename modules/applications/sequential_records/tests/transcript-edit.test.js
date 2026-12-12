'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {allows, transcriptPanel} = require('../web/sequential-records.js');
const id = '01a175eb-f380-7c19-9c9f-b0cff68c3c60';
const path = `/v1/records/transcript_segment/${id}`;
const record = (version, text) => ({id, data_type:'transcript_segment', version, payload:{text}});
const html = '<img src=x onerror=alert(1)> **纯文本**';

// Minimal host elements: no HTML parser or global fetch, just the module's DOM operations.
function el(tag, cls, textContent = '') {
  return {
    tag, textContent, children:[],
    set innerHTML(_) { assert.fail('no HTML sink'); },
    setAttribute() {}, focus() {},
    append(...nodes) { this.children.push(...nodes.filter(n => typeof n !== 'string')); },
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
    contains(node) { return this.children.includes(node); },
    remove() { this.removed = true; },
  };
}
function setup(read, write = () => assert.fail('unexpected PATCH')) {
  const controller = new AbortController();
  const calls = [], preview = el('p', '', '摘录');
  const ctx = {el, signal:controller.signal,
    button(text, click) { return Object.assign(el('button', '', text), {click}); },
    request(target, signal, options) {
      assert.equal(signal, controller.signal);
      calls.push({target, ...options});
      return write(JSON.parse(options.body));
    },
  };
  const panel = transcriptPanel(ctx, {get:read}, id, preview);
  const [edit, history, notice, editor, versions] = panel.children;
  return {controller, edit, history, notice, editor, versions, preview, calls};
}

test('only exact transcript routes and methods are permitted', () => {
  const history = path + '/history?after_version=0&limit=10';
  assert.ok(allows('GET', path) && allows('GET', history) && allows('PATCH', path + '/text'));
  for (const route of [path, path + '/text?x', path + '/text/', path.replace(id, '..') + '/text',
      path.replace('transcript_segment', 'audio_ref') + '/text']) assert.equal(allows('PATCH', route), false);
  assert.equal(allows('POST', path + '/text'), false);
  for (const route of [path + '/text', history + '&limit=10', history.replace('=0', '=-1'),
      history.replace('=10', '=11'), path + '?version=1']) assert.equal(allows('GET', route), false);
});

test('only a complete, matching version can initialize the editor', async () => {
  for (const data of [null, {...record(1, 'x'), id:'other'}, record(0, 'x'), record(1, null),
      {...record(1, 'x'), truncated:true}, {...record(1, 'x'), data_type:'audio_ref'},
      {...record(1, 'x'), payload:{text:'摘录', text_truncated:true}}]) {
    const ui = setup(async () => ({ok:!!data, data}));
    await ui.edit.click();
    assert.equal(ui.editor.children.length, 0);
    assert.equal(ui.preview.textContent, '摘录');
    assert.equal(ui.edit.disabled, false);
  }
});

test('full draft, Unicode limits, exact JSON, and safe success rendering', async () => {
  const full = '长'.repeat(6000) + html;
  const ui = setup(async target => {
    assert.equal(target, path); return {ok:true, data:record(4, full)};
  }, ({text}) => ({id, version:5, text}));
  await ui.edit.click();
  const [draft, save] = ui.editor.children;
  assert.equal(draft.value, full);
  for (const text of ['  \n', '字'.repeat(8193)]) { draft.value = text; await save.click(); }
  assert.equal(ui.calls.length, 0);
  const text = html + '\n' + '🎶'.repeat(8192 - html.length - 1);
  draft.value = text;
  await Promise.all([save.click(), save.click()]);
  assert.deepEqual(ui.calls, [{target:path + '/text', method:'PATCH',
    headers:{'Content-Type':'application/json'}, body:JSON.stringify({expected_version:4,text})}]);
  assert.equal(ui.preview.textContent, text);
  assert.equal(ui.editor.children.length, 0);
});

test('conflict keeps draft; latest version requires explicit confirmation before retry', async () => {
  let reads = 0;
  const ui = setup(async () => ({ok:true, data:++reads === 1 ? record(1,'初稿') : record(2,html)}),
    ({expected_version, text}) => {
      if (expected_version === 1) throw {status:409};
      return {id,version:3,text};
    });
  await ui.edit.click();
  const [draft, save, , compare] = ui.editor.children;
  draft.value = '我的草稿'; await save.click();
  assert.equal(draft.value, '我的草稿'); assert.equal(draft.readOnly, false);
  assert.equal(compare.children[1].textContent, html);
  assert.ok(save.disabled); await save.click(); assert.equal(ui.calls.length, 1);
  compare.children[2].click(); await save.click();
  assert.deepEqual(JSON.parse(ui.calls[1].body), {expected_version:2,text:'我的草稿'});
  assert.equal(ui.preview.textContent, '我的草稿');
});

test('history is paginated by version and rejected pages do not replace earlier entries', async () => {
  const paths = [], pages = [
    {items:[record(1,html)], next_after_version:1},
    {items:[record(3,'错误顺序')], next_after_version:null},
    {items:[record(2,'下一版')], next_after_version:null},
  ];
  const ui = setup(async target => { paths.push(target); return {ok:true, data:pages.shift()}; });
  await ui.history.click();
  const [list, more] = ui.versions.children;
  assert.equal(list.children[0].children[1].textContent, html);
  await more.click(); assert.equal(list.children.length, 1);
  await more.click(); assert.equal(list.children.length, 2); assert.ok(more.removed);
  assert.deepEqual(paths, [0,1,1].map(n => path + `/history?after_version=${n}&limit=10`));
});

test('host sends exact URLs without rewriting into the application namespace', async () => {
  const {scopedRequest} = require('../../../core/api/src/ear_api/static/module-ui.js');
  const calls = [];
  const win = {AbortSignal, fetch:async (url, options) => {
    calls.push([url, options.method]);
    return {ok:true, json:async () => ({})};
  }};
  const send = scopedRequest(win, allows, () => null, undefined, 'sequential_records');
  const {signal} = new AbortController();
  await send(path, signal);
  await send(path + '/history?after_version=1&limit=10', signal);
  await send(path + '/text', signal, {method:'PATCH', body:JSON.stringify({expected_version:1,text:html})});
  assert.deepEqual(calls, [[path,'GET'], [path + '/history?after_version=1&limit=10','GET'],
    [path + '/text','PATCH']]);
});

test('failed reconciliation keeps the editable draft, and a retry never patches by itself', async () => {
  const replies = [{ok:true, data:record(1,'初稿')}, {ok:false}, {ok:true, data:record(3,html)}];
  const ui = setup(async () => replies.shift(), () => { throw {status:409}; });
  await ui.edit.click();
  const [draft, save, , compare] = ui.editor.children;
  draft.value = '未保存'; await save.click();
  assert.equal(draft.readOnly, false);
  draft.value += '继续输入';
  await compare.children[0].click();
  assert.equal(ui.calls.length, 1); assert.equal(draft.value, '未保存继续输入');
  assert.equal(compare.children[1].textContent, html); assert.ok(save.disabled);
});

test('an unmounted page ignores late detail responses', async () => {
  const ui = setup(async () => ({ok:true, data:record(1,html)}));
  const pending = ui.edit.click(); ui.controller.abort(); await pending;
  assert.equal(ui.editor.children.length, 0);
});
