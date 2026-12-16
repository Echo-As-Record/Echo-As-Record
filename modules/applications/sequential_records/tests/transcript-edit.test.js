'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {allows, transcriptPanel} = require('../web/sequential-records.js');
const helpers = ['transcript.read', 'transcript.edit', 'material.read', 'material.delete'];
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
  const send = scopedRequest(win, allows, () => null, undefined, 'sequential_records', helpers);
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


// The same trusted adapter hosts the account-only device recordings panel.
const {mountRecordings, recordingPlayer, recordingQuery, processingText} = require('../web/sequential-records.js');
const {scopedRequest, MAX_AUDIO} = require('../../../core/api/src/ear_api/static/module-ui.js');
const {core} = require('../../../core/api/src/ear_api/static/workspace.js');
const receipt = '12345678-abcd-4321-8234-123456789abc';
const materials = '/v1/materials?kind=recording_audio', item = '/v1/materials/' + receipt;
const row = {kind:'recording_audio', version:1, id:receipt, source:'desktop:fixture', media_type:'audio/mp4',
  state:'dispatched', size:3, captured_at:'2026-12-01T00:00:00Z', ended_at:'2026-12-01T00:02:00Z'};

test('device originals bypass namespacing only for the exact approved module and verbs', async () => {
  const calls = [], signal = new AbortController().signal;
  const win = {AbortSignal, Blob, fetch:async (url, options) => {
    assert.equal(options.headers.Authorization, 'Bearer synthetic');
    assert.equal(options.credentials, 'omit'); assert.equal(options.redirect, 'error');
    calls.push([url, options.method]);
    if (options.method === 'DELETE') return new Response(null, {status:204});
    if (url.endsWith('/content')) return new Response('abc', {headers:{'Content-Length':'3', 'Content-Type':'audio/mp4'}});
    return new Response('{}');
  }};
  const send = scopedRequest(win, allows, () => 'synthetic', undefined, 'sequential_records', helpers);
  assert.equal(await (await send(item + '/content', signal)).text(), 'abc');
  await send(materials, signal); await send(item + '/processing', signal);
  await send(item + '/records?part=transcript&cursor=xyz', signal);
  assert.equal(await send(item, signal, {method:'DELETE'}), null);
  assert.deepEqual(calls, [[item+'/content','GET'], [materials,'GET'], [item+'/processing','GET'],
    [item+'/records?part=transcript&cursor=xyz','GET'], [item,'DELETE']]);
  for (const [method, route] of [['DELETE',item+'/content'], ['DELETE',item+'?x'], ['GET',item],
    ['GET',materials+'&account=other'], ['GET',materials+'&kind=recording_audio'], ['GET',item+'/content#x'],
    ['GET',item+'/records?part=all&cursor=x'], ['GET',item+'/records?cursor=x&part=ambient&x=1'],
    ['GET',item.replace(receipt,id)+'/content'], ['GET',materials+'&before=..'], ['GET',materials+'&source=foreign'],
    ['GET',item+'/processing?account=b'], ['POST',item], ['GET',materials+'&since=2026']]) {
    assert.equal(allows(method, route), false, route);
    await assert.rejects(send(route,signal,{method}));
  }
  for (const moduleId of ['activity_notes', null]) {
    const other = scopedRequest(win, () => true, () => assert.fail('unexpected token'), undefined, moduleId);
    await assert.rejects(other(item + '/content', signal));
    await assert.rejects(other(item, signal, {method:'DELETE'}));
  }
  await assert.rejects(send(item,signal,{method:'DELETE',body:'{}'}));
  await assert.rejects(send(item+'/content',signal,{headers:{Range:'bytes=0-1'}}));
  assert.equal(calls.length, 5);
});

test('media reader rejects oversized, short, mismatched and non-audio payloads', async () => {
  for (const [bytes, type] of [[MAX_AUDIO+1,'audio/mp4'], [4,'audio/wav'], [1,'audio/mp4'], [3,'text/html'], [0,'audio/wav']]) {
    const win = {AbortSignal, Blob, fetch:async () => new Response('abc', {headers:{'Content-Type':type,'Content-Length':String(bytes)}})};
    const send = scopedRequest(win, allows, () => null, undefined, 'sequential_records', helpers);
    await assert.rejects(send(item+'/content', new AbortController().signal));
  }
});

test('one player per mount; replacement and unmount release object URLs and ignore late reads', async () => {
  const controller = new AbortController(), released = [], slot = el('div');
  const blob = new Blob(['abc'], {type:row.media_type});
  let created = 0, resolve, request = async () => blob;
  const player = recordingPlayer({win:{AbortController, URL:{createObjectURL:() => ++created, revokeObjectURL:url => released.push(url)}},
    signal:controller.signal, request:(...args) => request(...args), button:el,
    el:tag => Object.assign(el(tag), {pause(){}, removeAttribute(){}, load(){}, play:async () => {}})});
  await player.open(row, slot); await player.open(row,slot);
  assert.deepEqual(released,[1]);
  request = () => new Promise(done => resolve=done);
  const pending = player.open(row,slot); controller.abort(); resolve(blob); await pending;
  assert.deepEqual(released,[1,2]); assert.equal(created,2); assert.equal(slot.children.length,0);
});

test('device page filters, pages, reads linked records and confirms deletion without unsafe rendering', async () => {
  const zone = core.makeZone('utc'), controller = new AbortController();
  const query = recordingQuery('2026-12-01', zone, row.source, receipt);
  assert.ok(query && allows('GET', query));
  const params = new URLSearchParams(query.split('?')[1]);
  assert.equal(Date.parse(params.get('until')) - Date.parse(params.get('since')), 86400000);
  assert.equal(params.get('source'), row.source); assert.equal(params.get('before'), receipt);
  const clicked = [], paths = [], sidebar = el('aside'), content = el('div');
  const win = {confirm:() => false}; let busy = true;
  const ctx = {win, el, sidebar, viewport:{}, signal:controller.signal, route:{query:new URLSearchParams()},
    button:(text,click) => Object.assign(el('button','',text), {click}),
    request:async (url, signal, options) => { clicked.push([url,options.method]); if (busy) throw {status:409}; }};
  const ui = {heading:el('h2'), content, zone, p:text=>el('p','',text),status:text=>el('p','',text),clockSpan:()=>''};
  const line = {id,start:row.captured_at,end:row.ended_at};
  const state = {id:receipt, state:'dispatched', job:{state:'succeeded', processors:[{phase:'speech',state:'failed'},{phase:'ambient',state:'succeeded'}]}};
  const replies = [{items:[row],next_before:receipt}, {items:[],next_before:null}, state, {recording:line,
    transcript:{items:[{...line,text:html}], next_cursor:'abc'}, ambient:{items:[{...line,label:'合成提示音'}], next_cursor:null}},
    {recording:line, transcript:{items:[{...line,text:'下一段'}],next_cursor:null}}];
  await mountRecordings(ctx,ui,{get:async url=>{ paths.push(url); return {ok:true,data:replies.shift()}; }});
  const [list,message,more] = content.children;
  assert.equal(list.children.length,1); await more.click(); assert.ok(more.hidden);
  const card = list.children[0], [, , tools, notice, , details] = card.children;
  await tools.children[1].click();
  assert.equal(details.children[0].textContent,'转写：失败 · 环境音：已完成');
  const results = details.children[1];
  assert.equal(results.children[1].children[1].textContent,html);
  assert.equal(results.children[5].children[1].textContent,'合成提示音');
  await results.children[2].click(); assert.equal(results.children[1].children[3].textContent,'下一段');
  assert.deepEqual(paths,[materials,materials+'&before='+receipt,item+'/processing',item+'/records',item+'/records?part=transcript&cursor=abc']);
  const remove = tools.children[3]; await remove.click(); assert.deepEqual(clicked,[]);
  win.confirm = () => true; await remove.click(); assert.match(notice.textContent,/稍后/); assert.ok(!card.removed);
  busy = false; await remove.click(); assert.ok(card.removed); assert.match(message.textContent,/已删除/);
  assert.deepEqual(clicked,[[item,'DELETE'],[item,'DELETE']]);
  assert.equal(processingText({...state,id:'mismatch'},receipt),null);
  assert.match(processingText({...state,job:null},receipt),/暂无/);
});
