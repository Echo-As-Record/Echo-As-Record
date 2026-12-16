'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const results = require('../../src/ear_api/static/results.js');
const shared = require('../../src/ear_api/static/web-reader.js');
const activity = require('../../../../applications/activity_notes/web/activity-notes.js');
const streams = require('../../../../applications/sequential_records/web/sequential-records.js');
const modules = require('../../src/ear_api/static/results-modules.js');
const recording = require('../../../../preprocessing/recording/web/recording.js');
const location = require('../../../../preprocessing/location/web/location-view.js');
const { scopedRequest } = require('../../src/ear_api/static/module-ui.js');
const { core } = require('../../src/ear_api/static/workspace.js');
const shell = fs.readFileSync(path.join(__dirname,'../../src/ear_api/static/results.html'),'utf8');
const id = '0199f0a0-0009-7aaa-9bbb-000000000001';
const ref = '0199f0a0-0002-7aaa-9bbb-000000000002';

test('first five seconds detect readiness quickly without shortening slow observation', () => {
  const delays = Array.from({length:39}, (_, i) => results.runtimePollDelay(i));
  assert.deepEqual(delays.slice(0, 12), Array(12).fill(500));
  assert.deepEqual(delays.slice(12), Array(27).fill(2000));
  assert.equal(delays.reduce((a,b) => a+b, 0), 60000);
  assert.equal(results.runtimePollDelay(39), null);
  assert.equal(results.runtimePollDelay(40), null);
});

test('readers validate dates, IDs, versions and source without carrying unrelated parameters', () => {
  const query = value => new URLSearchParams(value);
  assert.deepEqual(activity.activityQuery(query('date=2026-02-30&activity=bad&version=1&token=hidden')),
    {date:null,week:null,id:null,version:null});
  assert.deepEqual(activity.activityQuery(query('date=2024-02-29&activity='+id+'&version=2')),
    {date:'2024-02-29',week:null,id,version:2});
  assert.equal(activity.activityQuery(query('activity='+id+'&version=2147483648')).version,null);
  assert.equal(activity.activityParams({date:'2026-11-25',id,version:2,token:'private'}).toString(),
    'date=2026-11-25&activity='+id+'&version=2');
  assert.equal(activity.activityQuery(query('week=2026-11-01')).week,'2026-10-26');
  assert.equal(activity.activityQuery(query('week=2026-10-26&date=2026-11-02')).week,null);
  assert.equal(streams.streamQuery(query('source=librechat&source=legacy-ear')).source,'all');
  assert.equal(streams.streamParams({date:'2026-11-25',source:'legacy-ear',id}).toString(),
    'date=2026-11-25&source=legacy-ear');
});

test('calendar weeks are Monday to Sunday across years and DST', () => {
  assert.deepEqual(shared.datesFor('2027-01-01'), ['2026-12-28','2026-12-29','2026-12-30','2026-12-31','2027-01-01','2027-01-02','2027-01-03']);
  assert.deepEqual(shared.datesFor('2026-11-01'), ['2026-10-26','2026-10-27','2026-10-28','2026-10-29','2026-10-30','2026-10-31','2026-11-01']);
  assert.equal(shared.weekStart('2026-11-02'), '2026-11-02');
  assert.equal(shared.weekStart('2026-02-29'), null);
  assert.deepEqual(shared.datesFor('1899-12-31'), []);
  assert.equal(shared.datesFor('9999-12-26').at(-1), '9999-12-26');
});

test('notes match an explicit activity ID and current status; cursors cannot repeat', () => {
  const n = { id: 'note', current: true, payload: { activity_id: id, evidence_ids: [ref] } };
  assert.deepEqual(activity.notesFor([n, { ...n, current: false }, { ...n, payload: { activity_id: 'other' } }], id), [n]);
  const seen = new Set();
  assert.equal(shared.pageCursor(seen, 'first'), true);
  assert.equal(shared.pageCursor(seen, 'second'), true);
  assert.equal(shared.pageCursor(seen, 'first'), false);
  assert.equal(shared.pageCursor(seen, null), true);
});


test('coverage slots join adjacent bins and clip the last to the day boundary', () => {
  const range = {start:'2026-10-29T00:00:00Z',end:'2026-10-29T00:18:00Z'};
  const start = Date.parse(range.start);
  assert.deepEqual(shared.coverageSlots(range, '1101'), [[start,start+600000],[start+900000,Date.parse(range.end)]]);
  assert.equal(shared.coverageSlots(range, '11x1'), null);
  assert.equal(shared.coverageSlots(range, '111'), null);
});

test('week coverage validates each daylight saving day and treats unavailable separately from empty', () => {
  const zone = core.makeZone('local', ms => ms < Date.parse('2026-03-08T07:00:00Z') || ms >= Date.parse('2026-11-01T06:00:00Z') ? -300 : -240);
  const days = ['2026-03-08','2026-11-01'].map(d=>core.dayBounds(d,zone));
  const value = {slot_seconds:300,timeline:{state:'partial',days:['1'+'0'.repeat(275),'0'.repeat(299)+'1']},activity:{state:'unavailable',days:['','']}};
  const tracks = shared.weekTracks(value, days);
  assert.deepEqual(tracks[1][0].spans[0],[Date.parse(days[1].end)-300000,Date.parse(days[1].end)]);
  assert.equal(tracks[0][1].state,'unavailable');
  value.timeline.days[1] = '0'.repeat(288);
  assert.equal(shared.weekTracks(value,days),null);
});

test('results routes are GET allowlisted only for the opted-in shared client', () => {
  const { client } = require('../../src/ear_api/static/workspace.js');
  for (const path of ['/v1/timeline', '/v1/week-coverage', '/v1/source-timeline']) {
    assert.equal(client.pathOk(path), false);
    assert.equal(client.pathOk(path, true), true);
  }
  assert.equal(client.pathOk('/v1/recording-intervals'), false);
  assert.equal(client.pathOk('/v1/recording-intervals', true), false);
  assert.equal(client.pathOk('/v1/feedback', true), false);
  assert.equal(client.pathOk('//outside.invalid/v1/timeline', true), false);
});

test('source streams merge in true timestamp order within a millisecond', () => {
  const b = '2026-10-29T00:00:00';
  const first = {start:b+'.000001Z', id:'z'};
  const second = {start:b+'.000002Z', id:'a'};
  assert.deepEqual([second, first].sort(shared.chronological), [first, second]);
  assert.equal(shared.chronological({start:b+'Z', id:'z'}, {start:b+'.000000Z', id:'a'}) > 0, true);
});

test('Results shell does not preload module scripts or styles', () => {
  const head = shell.split('</head>')[0];
  assert.doesNotMatch(head, /\/results\/(?:module-assets\/|activity-notes\.|sequential-records\.|location-view\.|recording(?:-view)?\.)/);
  assert.match(head, /\/results\/results-modules\.js/);
  assert.doesNotMatch(shell, /活动与笔记|时序记录|切换周|渠道来源|id="(?:timeline|results)-view"/);
});

function manifest(id, key, assets = [key + '.js'], label = key) {
  return {id,frontend:{label,view_id:key,assets}};
}

test('only unique installed manifest views with bounded ordered assets are discoverable', () => {
  const gps = {...manifest('location_upload','location'),enabled:false};
  const audio = manifest('recording_upload','recording',['receipt.css','audio.js','recording.js']);
  const synthetic = manifest('third_module','third-view');
  synthetic.frontend.path = '//untrusted.invalid/bundle.js'; // The loader never uses path.
  assert.deepEqual([...modules.installedViews({modules:[gps,audio,synthetic]})], [
    ['location',{id:gps.id,key:'location',label:'location',assets:['location.js'],home:false,path:null}],
    ['recording',{id:audio.id,key:'recording',label:'recording',assets:audio.frontend.assets,home:false,path:null}],
    ['third-view',{id:synthetic.id,key:'third-view',label:'third-view',assets:['third-view.js'],home:false,path:null}]
  ]);
  const badRows = [
    {...synthetic,installed:false}, {...synthetic,id:'../x'}, manifest('other','https://example.invalid'),
    {id:'link_only',frontend:{label:'Link only',path:'/standalone/'}},
    {id:'no_assets',frontend:{label:'No assets',view_id:'no-assets',path:'/fixed/'}},
    manifest('no_label','no-label',['ok.js'],' '),
    ...[[], ['only.css'], ['ok.js','ok.js'], Array.from({length:9}, (_,i) => `part-${i}.js`)].map((assets,i) =>
      manifest('invalid_' + i,'invalid-' + i,assets)),
    ...['../evil.js','/evil.js','//outside.invalid/evil.js','https://outside.invalid/evil.js','folder/evil.js',
      'folder\\evil.js','a%2fb.js','evil.js?query=1','evil.css#fragment','evil.JS','evil.svg','evil.js\n', 'a'.repeat(56)+'.js'].map((asset,i) =>
      manifest('bad_' + i,'bad-' + i,['ok.js',asset]))
  ];
  assert.deepEqual([...modules.installedViews({modules:badRows})], []);
  assert.deepEqual([...modules.installedViews({modules:[gps,{id:gps.id},audio,manifest('other','recording') ]})], []);
  assert.throws(() => modules.installedViews({modules:'location'}));
  assert.throws(() => modules.installedViews({modules:Array(33)}));
});

test('shell routes reserve only their dispatch keys and the unique manifest home controls bare URLs', () => {
  const home = {...manifest('some_home','some-home')}; home.frontend.home = true;
  const other = manifest('other','other');
  const views = modules.installedViews({modules:[other,home]});
  const defaultView = modules.homeView(views);
  assert.equal(defaultView.key,'some-home');
  assert.equal(modules.homeView(modules.installedViews({modules:[other]})),null);
  other.frontend.home = true;
  assert.equal(modules.homeView(modules.installedViews({modules:[home,other]})),null);
  const route = modules.parseRoute('?view=module&item=some-home&custom=1&custom=2');
  assert.equal(route.kind,'module'); assert.equal(route.key,'some-home');
  assert.ok(route.query instanceof URLSearchParams);
  assert.deepEqual([...route.query],[['custom','1'],['custom','2']]);
  assert.equal(modules.queryHref(defaultView,defaultView,route.query),'/results/?custom=1&custom=2');
  assert.equal(modules.queryHref(views.get('other'),defaultView,'view=settings&item=abc&any=a+b'),
    '/results/?view=module&item=other&any=a+b');
  for (const q of ['view=module&item=__proto__','view=module&item=https://example.invalid',
    'view=settings&view=module&item=location','view=module&item=location&item=recording']) {
    assert.equal(modules.parseRoute('?'+q).key,null);
  }
  assert.equal(modules.moduleHref('location',id), '/results/?view=module&item=location&receipt=' + id);
  assert.equal(modules.moduleHref('recording','https://untrusted.invalid'), '/results/?view=module&item=recording');
  assert.equal(modules.moduleHref('__proto__'), '/results/');
});

test('audio uses raw supported bytes and explicit time zone; queued jobs make no running claim in receive-only mode', () => {
  const file = {name:'test.M4A',size:10};
  assert.deepEqual(recording.audioUpload(file,'2025-01-02T12:34','+05:30'),
    {body:file,headers:{'Content-Type':'audio/mp4','X-Recording-Started-At':'2025-01-02T12:34:00+05:30'}});
  assert.equal(recording.audioUpload({...file,name:'test.mp3'},'2026-01-02T12:34','+05:30'),null);
  assert.equal(recording.audioUpload(file,'2025-01-02T12:34','-00:00'),null);
  assert.equal(recording.audioUpload(file,'2025-01-02T12:34Z','+05:30'),null);
  assert.equal(recording.audioUpload(file,'2025-02-31T12:34','+05:30'),null);
  for (const phase of ['queued','processing','committing']) assert.match(recording.audioState(phase,false),/仅收件/);
  assert.match(recording.audioState('processing',undefined),/尚未确认/);
  assert.match(recording.audioState('processing',true),/任务报告正在处理/);
  assert.match(recording.audioState('committing',false,false),/已暂停/);
  assert.match(recording.audioState('committing',true,false),/已暂停/);
  assert.match(recording.audioState('blocked',true,true),/入库结果未知.*不要重新上传/);
  assert.match(recording.recordingLane(true,true),/已就绪/);
  assert.match(recording.recordingLane(true,true,{state:'ready',device:'cpu'}),/已就绪（CPU）/);
  assert.match(recording.recordingLane(true,false,{state:'starting',device:'cuda'}),/正在检查.*GPU/);
  assert.match(recording.recordingLane(true,true,{state:'ready',device:'npu'}),/已就绪（昇腾 NPU）/);
  assert.match(recording.recordingLane(true,false,{state:'unavailable'}),/暂不可用/);
  assert.match(recording.recordingLane(true,false),/仅收件/);
  assert.match(recording.recordingLane(false,true),/已暂停/);
  assert.match(recording.recordingLane(true,undefined),/无法确认/);
  assert.ok(!recording.audioState('succeeded',false).includes('已确认入库'));
});

test('recording guard separates server rejection from an uncertain browser timeout', async () => {
  assert.match(recording.uploadGuardError({status:408}),/接收录音超时/);
  assert.match(recording.uploadGuardError({status:507}),/暂存空间不足/);
  assert.match(recording.uploadGuardError({status:507,code:'recording_trial_storage_full'}),/试用存储已到上限/);
  assert.match(recording.uploadGuardError(new DOMException('', 'TimeoutError')),/未能确认收件.*不会自动重试/);
  assert.equal(recording.uploadGuardError({status:403}),undefined);
  const signal = new AbortController().signal;
  const calls = [];
  const request = async (...args) => {calls.push(args); return {id,state:'queued',duplicate:false};};
  const body = new Blob(['audio']);
  await recording.submit(request,{body},signal);
  await recording.readReceipt(request,id,signal);
  assert.deepEqual(calls, [
    [recording.endpoint,signal,{body,timeout:2000000}],
    [`${recording.receipts}/${id}`,signal,{timeout:20000}]
  ]);
});

test('scoped uploads preserve only the trial capacity code on 507', async () => {
  const response = (status, body) => new Response(body,{status});
  const code = 'recording_trial_storage_full';
  const signal = new AbortController().signal;
  for (const [method, status, body, expected] of [
    ['POST',507,JSON.stringify({code, private:'ignored'}),{status:507,code}],
    ['POST',507,'{"code":"other"}',{status:507}],
    ['POST',507,'<html>Proxy response</html>',{status:507}],
    ['POST',503,JSON.stringify({code}),{status:503}],
    ['GET',507,JSON.stringify({code}),{status:507}],
  ]) {
    const request = scopedRequest({AbortSignal,fetch:async () => response(status,body)},recording.allows,() => null);
    await assert.rejects(request(recording.endpoint,signal,method === 'POST' ? {body:'audio'} : undefined),
      error => { assert.deepEqual(error,expected); return true; });
  }
});

test('GPS preview/detail validate bounded server projections and allow explicitly selected historical points', () => {
  const point = {sampled_at:'1997-07-18T12:30:00.000001Z',latitude:90,longitude:-180};
  assert.ok(location.validPoints({point_count:1,points:[point]},false));
  assert.ok(location.validPoints({point_count:1,points:[{...point,sampled_at:'0099-07-18T12:30:00Z'}]},false));
  assert.ok(!location.validPoints({point_count:1,points:[{...point,sampled_at:'2025-02-31T12:30:00Z'}]},false));
  assert.ok(location.validPoints({point_count:1,points:[{...point,place_label:null}]},true));
  assert.ok(!location.validPoints({point_count:1,points:[point]},true));
  assert.ok(!location.validPoints({point_count:1,points:[{...point,latitude:91}]},false));
  assert.ok(!location.validPoints({point_count:2,points:[point]},false));
});


test('reviewed adapters are method- and endpoint-scoped before credentials or fetch', async () => {
  const gps = '/v1/location-uploads', audio = '/v1/recording-uploads';
  const calls = [];
  const win = {AbortSignal, fetch: async (path, options) => {
    calls.push({path, ...options}); return {ok:true,json:async () => ({})};
  }};
  const gpsRequest = scopedRequest(win,location.allows,() => 'fixture');
  const audioRequest = scopedRequest(win,recording.allows,() => 'fixture');
  const signal = new AbortController().signal, post = {body:'fixture'};
  for (const [request, path, options] of [
    [gpsRequest, gps + '/preview'], [gpsRequest, gps + '/' + id, post], [gpsRequest, audio],
    [audioRequest, audio + '/' + id + '/result', post], [audioRequest, gps, post],
    [audioRequest, audio + '/' + id + '/result?limit=16&part=transcript&part=ambient'],
    [audioRequest, audio + '/' + id + '/result?limit=16&part=transcript&cursor=x&other=y'],
    [audioRequest, '/v1/module-center'], [gpsRequest, '//example.invalid' + gps]
  ]) await assert.rejects(request(path,signal,options), /Unexpected module request/);
  assert.deepEqual(calls,[]);
  await gpsRequest(gps + '/preview',signal,post);
  await audioRequest(audio + '/' + id + '/result?limit=16&part=ambient&cursor=next',signal);
  assert.deepEqual(calls.map(c => [c.method,c.mode,c.credentials,c.redirect,c.headers.Authorization]),[
    ['POST','same-origin','omit','error','Bearer fixture'], ['GET','same-origin','omit','error','Bearer fixture']
  ]);
});

// Small DOM harness for the actual Results host. Only script/link loading and settings are stubbed.
function resultsHarness(rows, handlers, query = '', hasCenter = true) {
  class Element extends EventTarget {
    constructor(tag) {
      super(); this.tagName = tag.toUpperCase(); this.dataset = {}; this.attributes = new Map();
      this.children = []; this.classList = {remove() {}, toggle() {}};
    }
    append(...nodes) { for (const n of nodes) { if (typeof n !== 'string') n.parent = this; this.children.push(n); } }
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
    before(node) { node.parent = this.parent; this.parent.children.splice(this.parent.children.indexOf(this),0,node); }
    remove() { if (this.parent) this.parent.children = this.parent.children.filter(n => n !== this); }
    get firstChild() { return this.children[0]; }
    get childElementCount() { return this.children.length; }
    contains(node) { return node === this || this.children.some(child => child.contains?.(node)); }
    setAttribute(key,value) { this.attributes.set(key,value); }
    getAttribute(key) { return key === 'href' ? this.href : this.attributes.get(key); }
    removeAttribute(key) { this.attributes.delete(key); }
    getClientRects() { return []; }
    focus() {}
  }
  const rail = new Element('nav'), head = new Element('head'), nodes = new Map();
  for (const [,tag,id] of shell.matchAll(/<([a-z][a-z0-9-]*)\b[^>]*\bid="([a-z0-9-]+)"/g)) nodes.set(id,new Element(tag));
  const settingsLink = nodes.get('settings-link');
  settingsLink.href = '/results/?view=settings'; rail.append(settingsLink);
  const doc = new EventTarget();
  Object.assign(doc,{head,createElement:tag => new Element(tag),createElementNS:(_,tag) => new Element(tag),
    getElementById:id => nodes.get(id) || rail.children.find(child => child.dataset.moduleView === id)});
  const win = new EventTarget(), origin = 'https://results.example';
  const loaded = [], requests = [], scriptErrors = [], settings = [];
  head.append = element => {
    Element.prototype.append.call(head,element);
    const url = new URL(element.src || element.href);
    loaded.push(url.href);
    queueMicrotask(() => {
      if (!handlers.has(url.pathname)) { element.onerror?.(); return; }
      doc.currentScript = element.tagName === 'SCRIPT' ? element : null;
      try { handlers.get(url.pathname)?.(win); }
      catch (error) { scriptErrors.push(error); }
      finally { doc.currentScript = null; }
      element.onload?.();
    });
  };
  Object.assign(win,{document:doc,location:new URL('/results/' + query,origin),AbortController,AbortSignal,setTimeout,clearTimeout,
    history:{pushState(_state,_title,url) { win.location = new URL(url,origin); }},
    matchMedia:() => new EventTarget(), requestAnimationFrame:fn => setImmediate(fn),
    IntersectionObserver:class {disconnect() {}},
    EarResultsSettings:() => ({show(item) { settings.push(item); }, hide() {}}),
    async fetch(url, options) {
      const pathname = new URL(url,origin).pathname;
      requests.push([pathname,options.method]);
      const payload = pathname === '/v1/session' ? {test_no_auth:true,module_center:hasCenter,recording_upload:true}
        : pathname === '/v1/web-views' ? {modules:rows} : {items:[],next_cursor:null};
      return new Response(JSON.stringify(payload),{headers:{'Content-Type':'application/json'}});
    }});
  function click(id) {
    const event = new Event('click',{cancelable:true}); event.button = 0;
    doc.getElementById(id).dispatchEvent(event);
  }
  results.boot(win);
  return {win,doc,nodes,head,loaded,requests,scriptErrors,settings,click,origin,
    output:() => nodes.get('results-module-content').children.map(n => n.textContent),
    settle:() => new Promise(resolve => setImmediate(resolve))};
}

const asset = (id,name) => `/results/module-assets/${id}/${name}`;
const pass = {mount() {}};

test('all four rail tokens draw distinct shell icons before any adapter loads', async () => {
  const rows = ['calendar','sequence','pin','microphone','constructor','<svg onload="bad()"/>',null].map((icon,i) => {
    const row = manifest(`module_${i}`,`module-${i}`);
    row.frontend.rail_icon = icon;
    return row;
  });
  const h = resultsHarness(rows,new Map());
  await h.settle();
  assert.deepEqual(h.loaded,[]);
  const icons = rows.map((_,i) => h.doc.getElementById(`module-${i}`).innerHTML);
  assert.equal(new Set(icons).size,5);
  assert.deepEqual(icons.slice(4),Array(3).fill(icons.at(-1)));
  assert.ok(icons.every(markup => markup.startsWith('<svg') && !markup.includes('onload')));
});

test('Results lazily loads an installed collection view, in manifest order, and reuses its bundle', async () => {
  const id = 'third_module', key = 'third-view', names = ['third.css','helper.js','third.js'];
  const third = {...manifest(id,key,names,'<Third view>'),category:'collection'};
  third.frontend.path = '//outside.invalid/i.js'; third.frontend.icon = '<img src="/not-an-icon">';
  third.frontend.rail_icon = 'pin';
  const paths = names.map(name => asset(id,name));
  const calls = [];
  const handlers = new Map([[paths[0],null],[paths[1],() => calls.push('dependency')],[paths[2],win => {
    calls.push('register');
    win.EarWebModules.register(key,{icon:'<svg></svg>', async mount(ctx) {
      calls.push('mount');
      await assert.rejects(ctx.request('/v1/timeline',ctx.signal), /Unexpected module request/);
      ctx.reader.replaceChildren(ctx.el('h2',null,'Third mounted'));
    }});
  }]]);
  const h = resultsHarness([manifest('location_upload','location'),manifest('recording_upload','recording'),third],handlers);
  await h.settle();
  const tab = h.doc.getElementById('third-view');
  assert.deepEqual(h.loaded,[]);
  assert.equal(tab.title,'<Third view>');
  const coldIcon = tab.innerHTML;
  assert.match(coldIcon, /M20 10/);
  assert.throws(() => h.win.EarWebModules.register(key,pass), /Unexpected module registration/);
  h.click(tab.dataset.moduleView); await h.settle();
  assert.deepEqual(h.loaded, paths.map(p => h.origin + p));
  assert.deepEqual(calls,['dependency','register','mount']);
  assert.deepEqual(h.output(),['Third mounted']);
  assert.equal(h.head.children[0].media,'all');
  assert.equal(tab.innerHTML,coldIcon);
  h.click('settings-link'); await h.settle();
  assert.equal(h.head.children[0].media,'not all');
  assert.ok(!h.requests.some(([path]) => path === '/v1/module-center'));
  h.click(tab.dataset.moduleView); await h.settle();
  assert.deepEqual(h.loaded, paths.map(p => h.origin + p));
  assert.deepEqual(calls,['dependency','register','mount','mount']);
  assert.deepEqual(h.scriptErrors,[]);
});

test('failed assets and registrations do not break the other views or settings', async () => {
  const rows = ['missing','unregistered','wrong','duplicate','mount-error','good','malformed'].map(key =>
    manifest(key.replace('-','_'),key,key === 'malformed' ? ['ok.js','../escape.js'] : [key + '.js']));
  const register = key => win => win.EarWebModules.register(key,pass);
  const handlers = new Map([
    [asset('unregistered','unregistered.js'),null],
    [asset('wrong','wrong.js'),register('good')],
    [asset('duplicate','duplicate.js'),win => { register('duplicate')(win); register('duplicate')(win); }],
    [asset('mount_error','mount-error.js'),win => win.EarWebModules.register('mount-error',{mount() { throw Error('mount'); }})],
    [asset('good','good.js'),win => win.EarWebModules.register('good',{mount(ctx) {ctx.reader.replaceChildren(ctx.el('h2',null,'Good mounted'));}})]
  ]);
  const h = resultsHarness(rows,handlers,'?view=module&item=malformed');
  await h.settle();
  assert.match(h.output().at(-1),/未知或未登记/);
  assert.deepEqual(h.loaded,[]);
  h.win.history.pushState({},'','/results/?view=module&item=uninstalled');
  h.win.dispatchEvent(new Event('popstate')); await h.settle();
  assert.match(h.output().at(-1),/未知或未登记/);
  assert.deepEqual(h.loaded,[]);
  for (const key of ['missing','unregistered','wrong','duplicate','mount-error']) {
    h.click(key); await h.settle();
    assert.match(h.output().at(-1),/无法加载/);
  }
  h.click('good'); await h.settle();
  assert.deepEqual(h.output(),['Good mounted']);
  h.click('missing'); await h.settle();
  assert.equal(h.loaded.filter(url => url.endsWith('/missing.js')).length,1);
  h.click('settings-link'); await h.settle();
  assert.equal(h.settings.length,1);
  assert.equal(h.nodes.get('results-module-content').hidden,true);
  assert.equal(h.scriptErrors.length,2); // Wrong key and a second registration were rejected.
});

test('a configured standalone link is derived from the directory and no home displays a landing', async () => {
  const row = manifest('configured_entry','configured-entry'); row.frontend.path = '/standalone/';
  const h = resultsHarness([row],new Map(),'',false);
  await h.settle();
  const anchor = h.nodes.get('results-list-footer').children.find(a => a.href === '/standalone/');
  assert.ok(anchor);
  assert.match(h.output().at(-1),/请选择|请从导航栏/);
  assert.deepEqual(h.loaded,[]);
  assert.ok(!h.requests.some(([url]) => url === '/v1/module-center'));
});


test('shared helpers require explicit, independent operations, never a module ID', async () => {
  const sent = [];
  const win = {AbortSignal, fetch:async (path, options) => {
    sent.push([path, options.method]); return {ok:true, json:async () => ({})};
  }};
  const request = (id, caps) => scopedRequest(win, () => true, () => 'session', undefined, id, caps);
  const row = {...manifest('trusted_reader','trusted-reader'), ui_capabilities:['transcript.read','transcript.edit']};
  const discover = item => modules.installedViews({modules:[item]}).get('trusted-reader');
  assert.equal(discover(row).uiCapabilities, undefined);
  const view = discover({...row, query_namespace:true});
  const send = request(view.id, view.uiCapabilities), signal = new AbortController().signal;
  const path = '/v1/records/transcript_segment/01a175eb-f380-7c19-9c9f-b0cff68c3c60';
  const history = path + '/history?after_version=0&limit=10';
  const edit = {method:'PATCH', body:'{}'};
  await send(path,signal); await send(history,signal); await send(path+'/text',signal,edit);
  await assert.rejects(request('activity_notes')(path+'/text',signal,edit));
  await assert.rejects(request('sequential_records')(path,signal));
  await assert.rejects(request(null, view.uiCapabilities)(path,signal));
  await assert.rejects(request(view.id, ['transcript.read'])(path+'/text',signal,edit));
  await assert.rejects(request(view.id, ['transcript.edit'])(history,signal));
  const item = '/v1/materials/12345678-abcd-4321-8234-123456789abc';
  await assert.rejects(request(view.id, ['material.read'])(item,signal,{method:'DELETE'}));
  await assert.rejects(request(view.id, ['material.delete'])(item+'/content',signal));
  await assert.rejects(send(item+'/content',signal));
  await assert.rejects(send(path+'/text',signal,{body:'{}'}));
  await assert.rejects(send(path+'/text/../other',signal,edit));
  await assert.rejects(send(path.replace('transcript_segment','audio_ref')+'/text',signal,edit));
  await assert.rejects(send(path+'/text',signal,{method:'DELETE',body:'{}'}));
  assert.deepEqual(sent,[[path,'GET'],[history,'GET'],[path+'/text','PATCH']]);
});

test('installed HTTP query module uses its own namespace and only the current Web session', async () => {
  const sent = [];
  const win = {AbortSignal, fetch:async (path, options) => {sent.push([path, options]); return {ok:true, json:async () => ({items:[]})};}};
  const approved = modules.installedViews({modules:[{...manifest('activity_notes','activity-notes'), query_namespace:true}]}).get('activity-notes');
  assert.equal(approved.queryNamespace,true);
  const send = scopedRequest(win, activity.allows, () => 'synthetic-web-session', undefined, approved.id);
  const signal = new AbortController().signal;
  await send('/v1/timeline?start=x&end=y&limit=1',signal);
  assert.equal(sent[0][0],'/v1/apps/activity_notes/timeline?start=x&end=y&limit=1');
  assert.deepEqual(sent[0][1].headers,{Accept:'application/json',Authorization:'Bearer synthetic-web-session'});
  await assert.rejects(send('/v1/feedback',signal,{body:'{}'}));
  assert.equal(sent.length,1);
});


test('recording offers one whole day, contiguous days and the exact remainder; absent capability keeps 15 minutes', () => {
  const row = manifest('recording_upload','recording');
  const plan = (end, projected) => {
    const views = modules.installedViews({modules:[{...row,...projected}]});
    return recording.extractionWindows({start:'2026-01-01T12:34:56.123456Z',end}, views.get('recording').manualWindowSeconds);
  };
  const day = {manual_extract_max_seconds:86400};
  const one = plan('2026-01-02T12:34:56.123456Z',day);
  assert.equal(one.count,1); assert.deepEqual(one.at(0),{start:'2026-01-01T12:34:56.123456Z',end:'2026-01-02T12:34:56.123456Z'});
  assert.equal(one.at(1),null);
  const multi = plan('2026-01-03T12:34:56.123457Z',day);
  assert.equal(multi.count,3);
  assert.deepEqual(multi.at(0),one.at(0));
  assert.deepEqual(multi.at(1),{start:one.at(0).end,end:'2026-01-03T12:34:56.123456Z'});
  assert.deepEqual(multi.at(2),{start:multi.at(1).end,end:'2026-01-03T12:34:56.123457Z'});
  for(const legacy of [{},{manual_extract_max_seconds:900},{manual_extract_max_seconds:'86400'}]) {
    const intervals = plan('2026-01-02T12:34:56.123456Z',legacy);
    assert.equal(intervals.count,96); assert.equal(intervals.at(0).end,'2026-01-01T12:49:56.123456Z');
  }
  assert.equal(plan('2026-01-01T12:34:56.123456Z',day),null);
});


test('recording receipt page submits only the user-selected day, never automatic chunk confirmations', async () => {
  const code=fs.readFileSync(path.join(__dirname,'../../../../preprocessing/recording/web/recording-view.js'),'utf8');
  for (const [end,index,choices,selected] of [
    ['2026-01-02T06:00:00Z',0,0,null],
    ['2026-01-02T06:00:00Z',0,1,{start:'2026-01-01T06:00:00Z',end:'2026-01-02T06:00:00Z'}],
    ['2026-01-03T07:00:00Z',2,3,{start:'2026-01-03T06:00:00Z',end:'2026-01-03T07:00:00Z'}]
  ]) {
    const elements=[], writes=[];
    const el=(tag,_cls,textContent)=>{
      const node={tag,textContent,isConnected:true,selectedIndex:0,childNodes:[],addEventListener(){},setAttribute(){},
        append(...nodes){this.childNodes.push(...nodes);},replaceChildren(...nodes){this.childNodes=nodes;}};
      elements.push(node); return node;
    };
    const button=(title,click)=>Object.assign(el('button',null,title),{click});
    const panels=Object.fromEntries(['status','listStatus','detail','upload','refresh','list'].map(k=>[k,el('div')]));
    const byId=new Map(); let adapter;
    const win={AbortController,crypto:require('node:crypto').webcrypto,
      EarWebModules:{register(_key,implementation){adapter=implementation;}},
      EarModuleUI:{...require('../../src/ear_api/static/module-ui.js'),uploadPanels:()=>({...panels,active:()=>true,
        $:key=>{if(!byId.has(key))byId.set(key,el('div'));return byId.get(key);}})},
      EarRecording:{...recording,readReceipt:async()=>({state:'succeeded',id}),showResult:async()=>({start:'2026-01-01T06:00:00Z',end})}};
    require('node:vm').runInNewContext(code,{window:win,Uint8Array,Date});
    const row = manifest('recording_upload','recording');
    if (!choices) row.manual_extract_available = false;
    const view = modules.installedViews({modules:[row]}).get('recording');
    await adapter.mount({win,el,button,session:{managed_account_runtime:true},route:{receipt:id},
      manualExtractAvailable:view.manualExtractAvailable,
      signal:new AbortController().signal,manualWindowSeconds:86400,request:async(path,_signal,opts)=>{
        if(path===recording.endpoint) return {enabled:true,items:[]};
        assert.equal(path,'/v1/feedback'); assert.equal(adapter.allows('POST',path),true);
        writes.push(JSON.parse(opts.body));return {status:'accepted',business_status:'pending',integration:'existing_command',feedback_id:ref,root_feedback_id:ref};
      }});
    const select=elements.find(node=>node.id==='recording-extraction-window');
    if (!choices) {
      assert.equal(select,undefined);
      assert.equal(elements.some(node=>node.id==='recording-extract'),false);
      assert.equal(writes.length,0);
      continue;
    }
    assert.equal(select.childNodes.length,choices);
    select.selectedIndex=index;assert.equal(writes.length,0);
    await elements.find(node=>node.id==='recording-extract').click();
    assert.equal(writes.length,1);assert.deepEqual(writes[0].command,{kind:'extract',interval:selected});
  }
});
