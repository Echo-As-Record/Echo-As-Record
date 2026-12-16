/* Real Chromium smoke test of standalone flat assets under production CSP.
 * Synthetic API responses ONLY. This is not live-storage / production acceptance.
 * Enable with EAR_WORKSPACE_BROWSER=1; optional EAR_CHROME points to headless-shell.
 */
'use strict';
function fixtureUrl(req) {
  const url = new URL(req.url, 'http://fixture.invalid');
  if (req.method === 'GET') {
    url.pathname = url.pathname
      .replace(/^\/v1\/client-support\/recording-receipts(?=\/|$)/, '/v1/recording-uploads')
      .replace(/^\/v1\/client-support\/location-receipts(?=\/|$)/, '/v1/location-uploads');
  }
  return url;
}

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const {spawn} = require('node:child_process');
const os = require('node:os');
const STATIC = path.resolve(__dirname, '../../src/ear_api/static');
const applications = path.resolve(__dirname, '../../../../applications');
const preprocessing = path.resolve(__dirname, '../../../../preprocessing');
const appIds = ['activity_notes','sequential_records'];
const appViews = appIds.map(id => {
  const {metadata,frontend} = require(path.join(applications, id, 'web/manifest.json'));
  return {id,category:metadata.category,frontend};
});
const activityTab = '[data-module-view="activity-notes"]', streamTab = '[data-module-view="sequential-records"]';
const recordingWeb = path.join(preprocessing, 'recording/web');
const legacyRecording = path.join(preprocessing, 'recording/src/ear_adapter/recording_page');
const MODULE_ASSETS = new Map([
  ['/results/web-reader.js','web-reader.js'],
  ['/results/results-user-modules.js','results-user-modules.js'],
  ...[...appIds.map(id => [id, path.join(applications,id,'web')]),
    ['location_upload', path.join(preprocessing,'location/web')], ['recording_upload', recordingWeb]]
    .flatMap(([id,dir]) => require(path.join(dir,'manifest.json')).frontend.assets.map(name =>
      [`/results/module-assets/${id}/${name}`,path.join(dir,name)])),
  ['/results/module-ui.js','module-ui.js'], ['/results/results-modules.js','results-modules.js'],
  ...['recording.js','recording-view.css'].map(name => ['/recording-upload/'+name,path.join(recordingWeb,name)]),
  ...['recording-upload.js','recording-upload.css'].map(name => ['/recording-upload/'+name,path.join(legacyRecording,name)]),
  ['/recording-upload/',path.join(legacyRecording,'recording-upload.html')], ['/recording-upload/module-ui.js','module-ui.js']
]);
const mock = (() => {
 const module = {exports:{}};
'use strict';
/*
 * 工作台测试用的“合成世界”与模拟 API（只用于测试，页面里没有任何内置数据）。
 *
 * 所有数据都是合成的假数据（人物“合成人物甲”等），模拟的是当前 ear_api 的接口语义：
 *  - GET /v1/records/{type}：按 event_start 升序（无时间的排最后）再按 id；start/end 必须成对给出，否则 422；
 *    时间过滤沿用 TimeRange.overlaps 的规则；include_superseded 默认 false；游标不透明；
 *  - GET /v1/records/{type}/{id}[?version=]、/history?after_version&limit；
 *  - GET /v1/previews/person/{id}、/v1/actions/{id}/execution、/v1/feedback/{id}/status、/v1/me、/health/ready；
 *  - GET /v1/evidence/search：由 opts.evidence 决定是否“已启用”（否则 404，模拟主 agent 尚未注册路由）。
 */
const T = (s) => Date.parse(s);

function id(kind, n) {
  const k = { voiceprint: 1, transcript: 2, audio: 3, gps: 4, geocode: 5, person: 6, place: 7, attribution: 8, activity: 9, rule: 10, selection: 11, artifact: 12, suggestion: 13, feedback: 14, speaker: 15, phone: 16, batch: 17, root: 18 }[kind];
  return '0199f0a0-' + k.toString(16).padStart(4, '0') + '-7aaa-9bbb-' + String(n).padStart(12, '0');
}

const KIND_OF = { person: 'person', place: 'place', person_attribution: 'attribution', place_attribution: 'attribution', activity: 'activity', rule: 'rule', rule_selection: 'selection', artifact: 'artifact', action_suggestion: 'suggestion' };
function sem(type, n, version, payload, o) {
  const x = o || {};
  return {
    id: x.id || id(x.kind || KIND_OF[type], n), data_type: type, version: version, status: x.status || 'active',
    event_start: x.start === undefined ? null : x.start, event_end: x.end === undefined ? null : x.end,
    dedup_key: null, payload: payload, writer: x.writer || 'extraction', request_event_id: null,
    root_feedback_id: x.root || 'system', depth: x.depth || 0, skip_history: false,
    batch_id: id('batch', x.batch || version), created_at: x.created || '2026-10-29T07:00:00Z'
  };
}
function raw(type, kind, n, start, end, payload) {
  return {
    id: id(kind, n), data_type: type, version: 1, event_start: start, event_end: end, ingested_at: '2026-10-29T06:30:00Z',
    source: { device: 'phone-01', channel: 'octopus', user: 'default' }, adapter_version: 'test/0.1', dedup_key: type + ':' + n, payload: payload
  };
}

function createWorld() {
  const w = { records: [] };
  const add = (r) => { w.records.push(r); return r; };
  // 录音 09:00–09:30（UTC），一段转写在 09:05。
  add(raw('audio_ref', 'audio', 1, '2026-10-29T09:00:00Z', '2026-10-29T09:30:00Z', { media_type: 'audio/mp4', file_ref: { path: 'octopus/private/rec-0001.m4a', sha256: 'a'.repeat(64), size: 14680064 } }));
  add(raw('local_speaker', 'speaker', 1, '2026-10-29T09:00:00Z', '2026-10-29T09:30:00Z', { audio_ref_id: id('audio', 1), label: 'speaker_0' }));
  add(raw('voiceprint', 'voiceprint', 1, '2026-10-29T09:05:00Z', '2026-10-29T09:06:00Z', {
    local_speaker_id: id('speaker', 1), audio_ref_id: id('audio', 1), embedding: { values: Array.from({ length: 64 }, (_, i) => i / 100), shape: [64], dtype: 'float32' },
    sample_quality: 0.93, model_version: 'vp-1', transcript_segment_ids: [id('transcript', 1)]
  }));
  add(raw('transcript_segment', 'transcript', 1, '2026-10-29T09:05:00Z', '2026-10-29T09:05:20Z', {
    text: '我们下周三开会讨论预算，<b>不要</b>忘记', language: 'zh', overlap: false, local_speaker_id: id('speaker', 1), voiceprint_id: id('voiceprint', 1), audio_ref_id: id('audio', 1)
  }));
  add(raw('transcript_segment', 'transcript', 2, '2026-10-29T09:12:00Z', '2026-10-29T09:12:30Z', { text: '好的，下周三见', language: 'zh', overlap: false, local_speaker_id: id('speaker', 1), voiceprint_id: null, audio_ref_id: id('audio', 1) }));
  add(raw('gps_point', 'gps', 1, '2026-10-29T09:00:00Z', '2026-10-29T09:00:00Z', { latitude: 39.999, longitude: 116.326, accuracy_m: 12.5 }));
  add(raw('gps_point', 'gps', 2, '2026-10-29T09:10:00Z', '2026-10-29T09:10:00Z', { latitude: 40.001, longitude: 116.329, accuracy_m: 8 }));
  add(raw('gps_geocode', 'geocode', 1, '2026-10-29T09:00:00Z', '2026-10-29T09:00:00Z', {
    gps_point_id: id('gps', 1), status: 'ok', provider: 'nominatim', language: 'zh', formatted_address: '合成示例路 1 号', country: null, province: null, city: null, district: null, township: null, street: null, building_name: null, building_type: null, building_distance_m: null,
    query_coordinate: { latitude: 39.999, longitude: 116.326, crs: 'WGS84' }
  }));
  add(raw('phone_info', 'phone', 1, '2026-10-29T09:00:00Z', '2026-10-29T09:00:00Z', { kind: 'snapshot', state: { battery: 80 } }));
  // 人物：v1 未命名，v2 命名。
  add(sem('person', 1, 1, { name: null, display_number: 1, references: [id('voiceprint', 1)] }, { writer: 'recording_attribution', created: '2026-10-29T07:00:00Z' }));
  add(sem('person', 1, 2, { name: '合成人物甲', display_number: 1, references: [id('voiceprint', 1)] }, { writer: 'recording_attribution', created: '2026-10-29T08:00:00Z', root: id('feedback', 1), batch: 2 }));
  add(sem('place', 1, 1, { name: '合成会议室', references: [id('gps', 1), id('gps', 2)], is_unknown: false }, { writer: 'location_attribution' }));
  add(sem('place', 2, 1, { name: null, references: [], is_unknown: true }, { writer: 'location_attribution' }));
  add(sem('person_attribution', 1, 1, { subject_type: 'voiceprint', subject_id: id('voiceprint', 1), target_type: 'person', target_id: id('person', 1), user_protected: true }, { writer: 'recording_attribution', start: '2026-10-29T09:05:00Z', end: '2026-10-29T09:06:00Z' }));
  add(sem('activity', 1, 1, { start: '2026-10-29T09:00:00Z', end: '2026-10-29T09:30:00Z', title_md: '**预算会议**', description_md: '讨论下周三的预算安排。\n\n- 议题一\n- 议题二', evidence_ids: [id('transcript', 1), id('transcript', 2), id('gps', 1), id('voiceprint', 1)] }, { start: '2026-10-29T09:00:00Z', end: '2026-10-29T09:30:00Z' }));
  add(sem('activity', 2, 1, { start: '2026-10-29T10:00:00Z', end: '2026-10-29T10:10:00Z', title_md: '午间散步', description_md: '', evidence_ids: [] }, { start: '2026-10-29T10:00:00Z', end: '2026-10-29T10:10:00Z' }));
  add(sem('rule', 1, 1, { scope: '会议类活动', instruction: '提取待办事项并给出提醒', action: 'reminder', activity_id: null, enabled: true }));
  add(sem('rule', 1, 2, { scope: '会议类活动', instruction: '提取待办事项和结论，并给出提醒', action: 'reminder', activity_id: null, enabled: true }, { batch: 2 }));
  add(sem('rule_selection', 1, 1, { activity_id: id('activity', 1), rule_ids: [id('rule', 1)] }, { start: '2026-10-29T09:00:00Z', end: '2026-10-29T09:30:00Z' }));
  add(sem('artifact', 1, 1, { activity_id: id('activity', 1), rule_id: id('rule', 1), rule_version: 1, body_md: '# 会议纪要\n\n- [ ] 准备预算表\n\n![像素](https://tracker.example/p.gif) [官网](javascript:alert(1)) <script>alert(1)</script>', evidence_ids: [id('transcript', 1)], action_reason: '会议里提到截止时间', run_id: 'run-1', manual: false, source: 'automatic' }, { start: '2026-10-29T09:00:00Z', end: '2026-10-29T09:30:00Z' }));
  add(sem('artifact', 1, 2, { activity_id: id('activity', 1), rule_id: id('rule', 1), rule_version: 2, body_md: '# 会议纪要（修订）\n\n- [x] 准备预算表\n- [ ] 发邮件', evidence_ids: [id('transcript', 1)], action_reason: '会议里提到截止时间', run_id: 'run-2', manual: false, source: 'automatic' }, { start: '2026-10-29T09:00:00Z', end: '2026-10-29T09:30:00Z', batch: 2 }));
  add(sem('action_suggestion', 1, 1, { artifact_id: id('artifact', 1), artifact_version: 1, action: { kind: 'reminder', title: '准备预算表', notes: '周三前', due_at: '2026-10-30T01:00:00Z' }, state: 'pending' }, { start: '2026-10-29T09:00:00Z', end: '2026-10-29T09:30:00Z' }));
  add(raw('feedback', 'feedback', 1, '2026-10-29T08:00:00Z', '2026-10-29T08:00:00Z', { module: 'recording_attribution', command: { kind: 'rename', target_id: id('person', 1), name: '合成人物甲' }, integration: 'pending_contract' }));
  return w;
}

function overlaps(rs, re, s, e) {
  if (s === null || e === null) return false;
  const a = T(rs), b = T(re), x = T(s), y = T(e);
  if (a === b) return false;
  if (x === y) return a <= x && x < b;
  return x < b && y > a;
}

function createHandler(world, opts) {
  const o = Object.assign({ role: 'user', evidence: true, denied: [], fail: {}, evidenceItems: null, pageCap: 1000 }, opts);
  const log = [];
  function current(recs) {
    const byId = new Map();
    recs.forEach((r) => { const c = byId.get(r.id); if (!c || r.version > c.version) byId.set(r.id, r); });
    return Array.from(byId.values());
  }
  function handle(call) {
    log.push(call.url);
    const url = new URL(call.url, 'http://x');
    const p = url.pathname;
    const q = url.searchParams;
    const bad = (status, code) => ({ status: status, body: { code: code } });
    if (o.fail[p] !== undefined) return o.fail[p];
    if (p === '/health/ready' || p === '/v1/client-support/diagnostics') return { body: { status: 'ready', scope: 'api_storage_connectivity' } };
    if (p === '/v1/me') return { body: { subject: 'tester', role: o.role } };
    let m;
    if ((m = /^\/v1\/records\/([a-z_]+)\/?$/.exec(p))) {
      const type = m[1];
      if (o.denied.includes(type)) return bad(403, 'forbidden');
      if ((q.has('start') || q.has('end')) && !(q.has('start') && q.has('end'))) return bad(422, 'invalid_input');
      const limit = parseInt(q.get('limit') || '50', 10);
      let rows = world.records.filter((r) => r.data_type === type);
      // 原始数据没有 status 字段（版本恒为 1，永远有效）；只有语义记录会被整体替代。
      rows = q.get('include_superseded') === 'true' ? current(rows) : current(rows).filter((r) => r.status === undefined || r.status === 'active');
      if (q.has('start')) rows = rows.filter((r) => overlaps(q.get('start'), q.get('end'), r.event_start, r.event_end));
      rows.sort((a, b) => (a.event_start === null) - (b.event_start === null) || String(a.event_start).localeCompare(String(b.event_start)) || a.id.localeCompare(b.id));
      const off = q.has('cursor') ? parseInt(q.get('cursor').replace('off:', ''), 10) : 0;
      const page = rows.slice(off, off + limit);
      return { body: { items: page, next_cursor: off + limit < rows.length ? 'off:' + (off + limit) : null, consistency: 'live' } };
    }
    if ((m = /^\/v1\/records\/([a-z_]+)\/([0-9a-f-]{36})\/history$/.exec(p))) {
      if (o.denied.includes(m[1])) return bad(404, 'not_found');
      const vs = world.records.filter((r) => r.id === m[2] && r.data_type === m[1]).sort((a, b) => a.version - b.version);
      if (!vs.length) return bad(404, 'not_found');
      const after = parseInt(q.get('after_version') || '0', 10), limit = parseInt(q.get('limit') || '50', 10);
      const items = vs.filter((r) => r.version > after).slice(0, limit);
      const last = items.length ? items[items.length - 1].version : after;
      return { body: { items: items, next_after_version: last < vs[vs.length - 1].version ? last : null } };
    }
    if ((m = /^\/v1\/records\/([a-z_]+)\/([0-9a-f-]{36})$/.exec(p))) {
      if (o.denied.includes(m[1])) return bad(404, 'not_found');
      const vs = world.records.filter((r) => r.id === m[2] && r.data_type === m[1]).sort((a, b) => a.version - b.version);
      if (!vs.length) return bad(404, 'not_found');
      const want = q.has('version') ? parseInt(q.get('version'), 10) : vs[vs.length - 1].version;
      const hit = vs.find((r) => r.version === want);
      return hit ? { body: hit } : bad(404, 'not_found');
    }
    if ((m = /^\/v1\/previews\/person\/([0-9a-f-]{36})$/.exec(p))) {
      const n = world.records.filter((r) => r.data_type === 'person_attribution' && r.payload.target_id === m[1]).length;
      return { body: { person_id: m[1], attributed_records: n, candidate_identity: null } };
    }
    if ((m = /^\/v1\/actions\/([0-9a-f-]{36})\/execution$/.exec(p))) {
      return { body: { suggestion_id: m[1], suggestion_version: 1, suggestion_state: 'pending', suggestion_status: 'active', executor_state: 'disabled', journal_revision: null, execution_enabled: false, verification_enabled: false, recovery_protocol: 'pending_extraction_collaboration', blocker: 'extraction_execution_recovery_protocol_pending' } };
    }
    if ((m = /^\/v1\/feedback\/([0-9a-f-]{36})\/status$/.exec(p))) {
      return { body: { feedback_id: m[1], status: 'pending', completion_source: null, status_scope: 'feedback_processing_not_external_execution', integration: 'attribution_result_query' } };
    }
    if (p === '/v1/evidence/search') {
      if (!o.evidence) return bad(404, 'not_found');
      const phrase = q.get('q');
      const items = (o.evidenceItems || world.records.filter((r) => r.data_type === 'transcript_segment' && r.payload.text.includes(phrase) && overlaps(q.get('start'), q.get('end'), r.event_start, r.event_end)).map((r) => ({
        transcript_segment_id: r.id, transcript_segment_version: 1, start: r.event_start, end: r.event_end, text: r.payload.text, local_speaker_id: r.payload.local_speaker_id,
        voiceprint_id: r.payload.voiceprint_id, audio_ref_id: r.payload.audio_ref_id,
        playback: { audio_ref_id: r.payload.audio_ref_id, start_seconds: (T(r.event_start) - T('2026-10-29T09:00:00Z')) / 1000, end_seconds: (T(r.event_end) - T('2026-10-29T09:00:00Z')) / 1000 }, playback_status: 'available',
        attribution: r.payload.voiceprint_id ? { id: id('attribution', 1), version: 1, person_id: id('person', 1), person_version: 2, person_status: 'active', name: '合成人物甲' } : null,
        attribution_status: r.payload.voiceprint_id ? 'resolved' : 'no_voiceprint'
      })));
      return { body: { items: items, next_cursor: null, truncated: false, scanned: items.length, consistency: 'live_best_effort', report: { stop_reason: 'exhausted', continuation: 'exhausted', pages: 1, calls: 3, read_rows: items.length, row_bytes: 100, deadline_mode: 'cooperative' } } };
    }
    return bad(404, 'not_found');
  }
  handle.log = log;
  handle.options = o;
  return handle;
}

module.exports = { createWorld, createHandler, id, sem, raw };

 return module.exports;
})();

const sleep = ms => new Promise(r=>setTimeout(r,ms));
const HEADERS = {
  'Cache-Control':'no-store','Pragma':'no-cache','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer',
  'Content-Security-Policy':"default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
};
function cdp(url) {
  const socket = new WebSocket(url); let seq=0;
  const pending=new Map(), events=[];
  const ready=new Promise((resolve,reject)=>{socket.addEventListener('open',resolve,{once:true});socket.addEventListener('error',reject,{once:true});});
  socket.addEventListener('message',event=>{
    const data=JSON.parse(event.data);
    if(data.id && pending.has(data.id)){
      const p=pending.get(data.id);pending.delete(data.id);clearTimeout(p.timer);
      data.error?p.reject(Error(data.error.message)):p.resolve(data.result);
    }else events.forEach(f=>f(data));
  });
  return {ready, on:f=>events.push(f), close:()=>socket.close(), send(method,params={}){
    return new Promise((resolve,reject)=>{const id=++seq;const timer=setTimeout(()=>{pending.delete(id);reject(Error('CDP timeout: '+method));},10000);pending.set(id,{resolve,reject,timer});socket.send(JSON.stringify({id,method,params}));});
  }};
}

test('flat browser: actual DOM/CSP/mobile/session/history/evidence/get-only flows',
  {skip:process.env.EAR_WORKSPACE_BROWSER!=='1', timeout:60000}, async t=>{
  const token='B'.repeat(43), world=mock.createWorld(), handler=mock.createHandler(world);
  const requests=[], assets=[], errors=[], offOrigin=[];
  let denyPeople=false, unauthorized=false;
  const server=http.createServer((req,res)=>{
    const url=fixtureUrl(req);
    const send=(status,body,type='application/json')=>{res.writeHead(status,{'Content-Type':type,...HEADERS});res.end(body);};
    const files={'/workspace/':'workspace.html','/workspace/workspace.js':'workspace.js','/workspace/workspace.css':'workspace.css'};
    if(files[url.pathname]){assets.push(url.pathname);const file=files[url.pathname];return send(200,fs.readFileSync(path.join(STATIC,file)),file.endsWith('.html')?'text/html; charset=utf-8':file.endsWith('.js')?'text/javascript; charset=utf-8':'text/css; charset=utf-8');}
    if(!url.pathname.startsWith('/v1/')&&!url.pathname.startsWith('/health/'))return send(404,'{"code":"not_found"}');
    requests.push({method:req.method,url:req.url,hasAuth:!!req.headers.authorization});
    assert.equal(req.method,'GET');assert.ok(!req.url.includes(token));
    if(url.pathname==='/v1/session')return send(200,JSON.stringify({test_no_auth:false}));
    if(!url.pathname.startsWith('/health/')&&(unauthorized||req.headers.authorization!=='Bearer '+token))return send(401,'{"code":"unauthenticated"}');
    if(denyPeople&&url.pathname==='/v1/records/person')return send(403,'{"code":"forbidden"}');
    const result=handler({url:req.url});send(result.status||200,JSON.stringify(result.body));
  });
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  t.after(()=>server.close());
  const origin='http://127.0.0.1:'+server.address().port;
  const cache=path.join(os.homedir(),'.cache/ms-playwright');
  const chrome=process.env.EAR_CHROME || path.join(cache,fs.readdirSync(cache).filter(n=>n.startsWith('chromium_headless_shell')).sort().pop(),'chrome-headless-shell-linux64/chrome-headless-shell');
  assert.ok(fs.existsSync(chrome),'set EAR_CHROME to an existing Chromium executable; no downloads');
  const profile=fs.mkdtempSync(path.join(os.tmpdir(),'ear-flat-browser-'));
  t.after(()=>fs.rmSync(profile,{recursive:true,force:true}));
  const proc=spawn(chrome,['--no-sandbox','--disable-gpu','--disable-background-networking','--disable-component-update','--disable-sync','--no-first-run','--remote-debugging-address=127.0.0.1','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],{stdio:['ignore','ignore','pipe']});
  t.after(()=>proc.kill());
  const debug=await new Promise((resolve,reject)=>{
    const timeout=setTimeout(()=>reject(Error('Chromium startup timeout')),10000);let output='';
    proc.once('error',e=>{clearTimeout(timeout);reject(e);});
    proc.stderr.on('data',b=>{output+=b;const m=/DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/.exec(output);if(m){clearTimeout(timeout);resolve(m[1]);}});
  });
  const targets=await (await fetch('http://127.0.0.1:'+debug+'/json')).json();
  const c=cdp(targets.find(x=>x.type==='page').webSocketDebuggerUrl);await c.ready;t.after(()=>c.close());
  c.on(d=>{
    if(d.method==='Runtime.exceptionThrown')errors.push(d.params.exceptionDetails.text);
    if(d.method==='Log.entryAdded' && /Content Security Policy|Refused to/.test(d.params.entry.text))errors.push(d.params.entry.text);
    // Native date inputs may emit a browser-internal data: calendar icon (not a network request).
    if(d.method==='Network.requestWillBeSent'&&!d.params.request.url.startsWith('data:')&&!d.params.request.url.startsWith(origin+'/'))offOrigin.push(d.params.request.url);
  });
  for(const domain of ['Page','Runtime','Log','Network'])await c.send(domain+'.enable');
  const evaluate=async expression=>{const r=await c.send('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});assert.equal(r.exceptionDetails,undefined,JSON.stringify(r.exceptionDetails));return r.result.value;};
  const until=async(expression,label)=>{for(let n=0;n<100;n++){if(await evaluate(expression))return;await sleep(40);}throw Error('Timed out: '+label);};
  const text=()=>evaluate('document.getElementById("view-root").textContent');
  const visit=async(hash,needle)=>{await evaluate('location.hash='+JSON.stringify(hash));await until('document.getElementById("view-root").textContent.includes('+JSON.stringify(needle)+')',hash);};
  await c.send('Emulation.setDeviceMetricsOverride',{width:1280,height:900,deviceScaleFactor:1,mobile:false});
  await c.send('Page.navigate',{url:origin+'/workspace/'});
  await until('!!document.getElementById("view-title") && document.getElementById("view-root").textContent.includes("请先连接")','boot');
  assert.ok((await text()).includes('请先连接'));assert.deepEqual(requests.map(r=>r.url),['/v1/session']);
  assert.deepEqual(assets.sort(),['/workspace/','/workspace/workspace.css','/workspace/workspace.js']);
  await evaluate(`document.getElementById('token-input').value=${JSON.stringify(token)};document.getElementById('connect-form').dispatchEvent(new Event('submit',{cancelable:true}));`);
  await until('document.getElementById("session-badge").textContent.includes("tester")','connect');
  assert.equal(await evaluate('document.getElementById("token-input").value'),'');
  await until('document.getElementById("view-root").textContent.includes("有数据")','overview probes');
  for(const [hash,needle] of [
    ['#/timeline','预算会议'],['#/activities/'+mock.id('activity',1),'规则选择'],
    ['#/artifacts/'+mock.id('artifact',1)+'/v/1','正在查看历史版本'],
    ['#/people/'+mock.id('person',1),'合成人物甲'],['#/places/'+mock.id('place',1),'合成示例路'],
    ['#/rules/'+mock.id('rule',1),'提取待办事项'],['#/actions/'+mock.id('suggestion',1),'准备预算表'],
    ['#/trace/person/'+mock.id('person',1),'版本历史'],['#/trace/gps_point','39.99900, 116.32600']]) await visit(hash,needle);
  await visit('#/trace/person/'+mock.id('person',1),'写入时有效');
  assert.ok((await text()).includes('无法展示真实依赖图'));
  await visit('#/artifacts/'+mock.id('artifact',1)+'/v/1','图片已屏蔽');
  const danger=await evaluate(`(()=>{const r=document.getElementById('view-root');return {scripts:r.querySelectorAll('script').length,images:r.querySelectorAll('img').length,external:[...r.querySelectorAll('a')].filter(a=>!a.getAttribute('href').startsWith('#/')).length,inline:r.querySelectorAll('[style],[onclick],[onerror]').length};})()`);
  assert.deepEqual(danger,{scripts:0,images:0,external:0,inline:0});
  await visit('#/timeline','预算会议');
  await evaluate(`const f=document.querySelector('.search-form');f.querySelector('input').value='下周三';f.dispatchEvent(new Event('submit',{cancelable:true}));`);
  await until('document.querySelector(".evidence-hits")?.textContent.includes("合成人物甲")','evidence search');
  assert.ok((await text()).includes('实时尽力而为'));
  await c.send('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true});
  assert.notEqual(await evaluate('getComputedStyle(document.getElementById("nav-toggle")).display'),'none', 'flex layout may blockify the visible button');
  await evaluate('document.getElementById("nav-toggle").click()');
  assert.equal(await evaluate('document.getElementById("nav-toggle").getAttribute("aria-expanded")'),'true');
  await evaluate('document.getElementById("nav-people").click()');
  await until('document.title.includes("人物")','mobile navigation');
  assert.equal(await evaluate('document.getElementById("nav-toggle").getAttribute("aria-expanded")'),'false');
  assert.equal(await evaluate('document.activeElement.id'),'view-title');
  assert.ok(await evaluate('document.documentElement.scrollWidth <= innerWidth + 1'),'mobile document should not overflow');
  denyPeople=true;
  await visit('#/rules','规则列表');await visit('#/people','没有读取');
  assert.ok(!(await text()).includes('合成人物甲'),'403 replaces data, not stale cache');
  denyPeople=false;unauthorized=true;
  await visit('#/activities','请先连接');
  assert.ok(!(await text()).includes('预算会议'));assert.equal(await evaluate('document.getElementById("session-badge").textContent'),'未连接');
  assert.equal(await evaluate('localStorage.length+sessionStorage.length'),0);
  assert.equal(requests.filter(r=>r.method!=='GET').length,0);
  assert.ok(requests.filter(r=>r.url.startsWith('/v1/')&&r.url!=='/v1/session').every(r=>r.hasAuth));
  assert.deepEqual(offOrigin,[]);assert.deepEqual(errors,[]);
  t.diagnostic('Real Chromium + synthetic same-origin API; '+requests.length+' GET requests; no external requests/CSP violations; desktop and 390px mobile checks passed.');
  // Close before removing the isolated browser profile, including on assertion failures.
  c.close();proc.kill();await new Promise(r=>proc.once('exit',r));
});

test('results browser: manifest home, independent activity history/notes and chronological source paging',
  {skip: process.env.EAR_WORKSPACE_BROWSER !== '1', timeout: 60000}, async t => {
  const world = mock.createWorld(), id = mock.id('activity', 1);
  const o = {start: '2026-10-29T09:00:00Z', end: '2026-10-29T09:30:00Z'};
  const v1 = world.records.find(r => r.id === id);
  world.records.push(mock.sem('activity', 1, 2, {...v1.payload, title_md: '新版预算会议'}, o));
  world.records.push(mock.sem('activity', 7, 1, {...v1.payload, title_md: '已替代活动'}, {...o, status: 'superseded'}));
  world.records.push(mock.sem('activity', 8, 1, {...v1.payload, title_md: '重叠但不同活动'}, o));
  world.records.push(mock.sem('artifact', 2, 1, {activity_id: id, body_md: '# 第二份笔记\n\n行内 $a^2+b^2=c^2$。\n\n![外部图片](https://tracker.example/pixel.png) [链接](https://example.test) <img src=x onerror=alert(1)>'}, o));
  world.records.push(mock.sem('artifact', 3, 1, {activity_id: mock.id('activity', 8), body_md: '不应串入的笔记'}, o));
  const late = {start:'2026-10-29T22:00:00Z', end:'2026-10-29T22:30:00Z'}, lateId = mock.id('activity', 9);
  world.records.push(mock.sem('activity', 9, 1, {title_md: '傍晚记录', description_md:'这是当天最后一项。'}, late));
  world.records.push(mock.sem('artifact', 9, 1, {activity_id: lateId, body_md: '下午的独立笔记'}, late));
  const handler = mock.createHandler(world), reqs = [], errors = [], external = [], bundles = [];
  let denyNotes = true, denyCoverage = true, noAuth = true;
  const token = 'A'.repeat(43);
  const event = (n, kind, source, hour, text='', title='', role=null) => ({id:mock.id('audio',100+n),kind,source,
    start:`2026-10-29T${hour}:00:00Z`,end:`2026-10-29T${hour}:00:00Z`,title,text,role,truncated:false});
  const formulas = '\n\n' + String.raw`行内 **\(x_i^2\)**、$\sqrt{2}$，金额 $5 和 $10、转义 \$x$、` + '`$not_math$`' + '\n\n' + String.raw`\[
\begin{aligned}
 f(x)&=\frac{1}{1+x^2}\\
 g(x)&=2
\end{aligned}
\]

$$\sum_{i=1}^{n} i$$

不可读：$\notarealcommand{x}$。不可信：$\includegraphics{https://tracker.example/math.svg}$。`;
  const sourceItems = [event(1,'audio_ref','legacy-ear','08'),event(2,'transcript_segment','legacy-ear','10','合成录音'),
    event(3,'chat_session','librechat','09','','合成会话'),event(4,'chat_message','librechat','12','**消息正文**\n\n- 第一条\n- 第二条\n\n```js\nlet n = 1;\n```\n\n<img src=https://tracker.example/evil.png> ![图](https://tracker.example/p.png) [链接](https://tracker.example)' + formulas,'','assistant'),
    event(5,'chat_attachment','librechat','13','','合成附件.txt'),event(6,'audio_ref','native-ear','14')];
  const longDay = '2026-10-30', sparseDay = '2026-10-31';
  const streamEvents = Array.from({length:52}, (_, i) => {
    const stamp = `${longDay}T09:${String(i).padStart(2,'0')}:00Z`;
    return {...event(20+i,'audio_ref','legacy-ear','09'),start:stamp,end:stamp};
  });
  let pauseNext = true;
  const server = http.createServer((req, res) => {
    const {pathname, search} = fixtureUrl(req);
    const send = (code, body, kind = 'application/json') => { res.writeHead(code, {'Content-Type': kind, ...HEADERS}); res.end(body); };
    const files = {'/results/': 'results.html', '/results/results.js': 'results.js', '/model-settings/model-settings.js': 'model-settings.js', '/results/results-settings.js': 'results-settings.js', '/results/module-center.js': 'module-center.js', '/results/results.css': 'results.css', '/results/katex.min.js': 'katex.min.js', '/workspace/workspace.js': 'workspace.js'};
    const file = files[pathname] || MODULE_ASSETS.get(pathname);
    if (pathname.startsWith('/results/module-assets/')) bundles.push(pathname);
    if (file) return send(200, fs.readFileSync(path.resolve(STATIC, file)), file.endsWith('.html') ? 'text/html; charset=utf-8' : file.endsWith('.js') ? 'text/javascript; charset=utf-8' : 'text/css');
    const q = new URLSearchParams(search);
    reqs.push({method: req.method, path: pathname, start: q.get('start'), source:q.get('source'), kind:q.get('kind'), cursor:q.get('cursor'), auth: req.headers.authorization === 'Bearer ' + token});
    if (pathname === '/v1/session') return send(200, JSON.stringify({test_no_auth:noAuth,chat_evidence_read:true}));
    if (pathname === '/v1/web-views') return send(200, JSON.stringify({modules:appViews}));
    if (!noAuth && req.headers.authorization !== 'Bearer ' + token) return send(401, '{"code":"unauthenticated"}');
    if (pathname === '/v1/source-timeline') {
      const kind = q.get('kind'), source = q.get('source'), cursor = q.get('cursor');
      if (q.get('start') === longDay+'T04:00:00Z') {
        if (kind !== 'audio_ref') return send(200, JSON.stringify({items:[],next_cursor:null}));
        if (cursor === '32' && pauseNext) return send(503, '{"code":"upstream_unavailable"}');
        const offset = Number(cursor || 0);
        return send(200, JSON.stringify({items:streamEvents.slice(offset, offset+16),next_cursor:offset+16<streamEvents.length?String(offset+16):null}));
      }
      if (q.get('start') === sparseDay+'T04:00:00Z') {
        const offset = Number(cursor || 0);
        if (kind !== 'audio_ref') return send(200, JSON.stringify({items:[],next_cursor:null}));
        if (offset < 4) return send(200, JSON.stringify({items:[],next_cursor:String(offset+1)}));
        if (offset === 5) return send(200, JSON.stringify({items:[],next_cursor:null}));
        const stamp = `${sparseDay}T10:00:00Z`;
        return send(200, JSON.stringify({items:[{...event(85,'audio_ref','legacy-ear','10'),start:stamp,end:stamp}],next_cursor:'5'}));
      }
      if (q.get('start') !== '2026-10-29T04:00:00Z') return send(200, JSON.stringify({items:[],next_cursor:null}));
      if (kind === 'audio_ref' && !cursor) return send(200, JSON.stringify({items:[],next_cursor:'audio-next'}));
      return send(200, JSON.stringify({items:sourceItems.filter(r=>r.kind===kind && (source==='all'||r.source===source)),next_cursor:null}));
    }
    if (pathname === '/v1/week-coverage') {
      if (denyCoverage) return send(503, '{"code":"upstream_unavailable"}');
      const days = q.get('days').split(',');
      const makeTrack = (track) => ({state:'ready',days:days.map(pair=>{
        const [start,end] = pair.split('/'), count = Math.ceil((Date.parse(end)-Date.parse(start))/300000);
        const bits = Array(count).fill('0');
        if (start.startsWith('2026-10-29')) { bits[60] = '1'; if (track==='timeline') bits[108] = '1'; }
        if (start.startsWith('2026-10-31') && track==='timeline') bits[86] = '1';
        return bits.join('');
      })});
      return send(200, JSON.stringify({slot_seconds:300,timeline:makeTrack('timeline'),activity:makeTrack('activity')}));
    }
    if (pathname.endsWith('/history')) return send(413, '{"code":"resource_limit"}');
    if (denyNotes && pathname === '/v1/records/artifact') return send(503, '{"code":"upstream_unavailable"}');
    const r = handler({url: (pathname === '/v1/timeline' ? '/v1/records/activity' : pathname) + search});
    send(r.status || 200, JSON.stringify(r.body));
  });
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  t.after(() => { server.close(); server.closeAllConnections(); });
  const origin = 'http://127.0.0.1:' + server.address().port;
  const cache = path.join(os.homedir(), '.cache/ms-playwright');
  const chrome = process.env.EAR_CHROME || path.join(cache, fs.readdirSync(cache).filter(n => n.startsWith('chromium_headless_shell')).sort().pop(), 'chrome-headless-shell-linux64/chrome-headless-shell');
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'ear-results-browser-'));
  const proc = spawn(chrome, ['--no-sandbox','--disable-gpu','--disable-background-networking','--disable-component-update','--disable-sync','--no-first-run','--remote-debugging-address=127.0.0.1','--remote-debugging-port=0','--user-data-dir=' + profile,'about:blank'], {stdio:['ignore','ignore','pipe']});
  const exited = new Promise(r => { proc.once('exit', r); proc.once('error', r); });
  t.after(async () => { proc.kill(); await exited; fs.rmSync(profile, {recursive:true,force:true}); });
  const debug = await new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(Error('Chromium startup timeout')), 10000);
    proc.once('error', e => { clearTimeout(timeout); reject(e); });
    proc.stderr.on('data', b => { const m = /DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/.exec(String(b)); if (m) { clearTimeout(timeout); resolve(m[1]); } });
  });
  const targets = await (await fetch('http://127.0.0.1:' + debug + '/json')).json();
  const c = cdp(targets.find(x => x.type === 'page').webSocketDebuggerUrl); await c.ready; t.after(() => c.close());
  c.on(d => {
    if (d.method === 'Runtime.exceptionThrown') errors.push(d.params.exceptionDetails.text);
    if (d.method === 'Log.entryAdded' && /Content Security Policy|Refused to/.test(d.params.entry.text)) errors.push(d.params.entry.text);
    if (d.method === 'Network.requestWillBeSent' && !d.params.request.url.startsWith(origin + '/') && !d.params.request.url.startsWith('data:')) external.push(d.params.request.url);
  });
  for (const domain of ['Page','Runtime','Log','Network']) await c.send(domain + '.enable');
  const evaluate = async expression => {
    const r = await c.send('Runtime.evaluate', {expression,awaitPromise:true,returnByValue:true});
    assert.equal(r.exceptionDetails, undefined, JSON.stringify(r.exceptionDetails)); return r.result.value;
  };
  const until = async (expression, label) => {
    for (let n = 0; n < 120; n++) { if (await evaluate(expression)) return; await sleep(35); }
    throw Error('Timed out: ' + label + ' ' + JSON.stringify({requests: reqs.slice(-7), ui: await evaluate('document.getElementById("connection-status")?.textContent'), search: await evaluate('location.search')}));
  };
  let scheme = 'light', motion = 'no-preference';
  const media = () => c.send('Emulation.setEmulatedMedia', {features: [
    {name:'prefers-color-scheme',value:scheme},{name:'prefers-reduced-motion',value:motion}]});
  const setScheme = value => { scheme = value; return media(); };
  const setMotion = value => { motion = value; return media(); };
  const appearance = () => evaluate(`(() => {
    const style = (sel, property) => getComputedStyle(document.querySelector(sel))[property];
    return {page: style('body', 'backgroundColor'), panel: style('.reader-pane', 'backgroundColor'),
      sidebar: style('.list-panel', 'backgroundColor'), ink: style('body', 'color'),
      muted: style('.axis-marker', 'color'), scheme: style('#activity-notes-previous', 'colorScheme')};
  })()`);
  const contrast = (a, b) => {
    const light = (rgb) => rgb.match(/\d+/g).reduce((sum, n, i) => {
      const v = Number(n) / 255;
      return sum + [0.2126, 0.7152, 0.0722][i] * (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
    }, 0);
    const x = light(a), y = light(b);
    return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
  };
  const day = '2026-10-29';
  const first = `.feed-activity[data-activity="${id}"]`;
  const later = `.feed-activity[data-activity="${lateId}"]`;
  const textIn = (sel, str) => `document.querySelector(${JSON.stringify(sel)})?.textContent.includes(${JSON.stringify(str)})`;
  const marker = `.axis-marker[data-activity="${lateId}"]`;
  const toggle = 'document.getElementById("sidebar-toggle").click()';
  const go = async (target) => c.send('Page.navigate', {url: origin + target});
  const click = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
  await setScheme('light');
  await c.send('Emulation.setTimezoneOverride', {timezoneId: 'America/New_York'});
  await c.send('Emulation.setDeviceMetricsOverride', {width:1280,height:500,deviceScaleFactor:1,mobile:false});
  await go('/results/?date=' + day);
  await until(textIn(first,'读取笔记失败'), 'first note failure');
  await until('!document.querySelector(".coverage-mini [data-state=pending]")', 'weekly previews settle');
  assert.ok(await evaluate('!document.querySelector("body > header, #week-range, #zone, .day details, .day ul, .back-link, .panel-fold")'));
  assert.equal(await evaluate('document.querySelector("#results-module-list-heading").textContent'), '活动与笔记');
  assert.deepEqual(await evaluate('[...document.querySelectorAll(".list-head nav button")].map(x=>x.id)'), ['activity-notes-previous','activity-notes-next']);
  assert.equal(await evaluate('document.querySelector(".list-panel footer a").pathname'), '/workspace/');
  assert.deepEqual(await evaluate('[...document.querySelectorAll(".icon-rail .rail-icon:not([hidden])")].map(x=>x.dataset.moduleView || x.id)'), ['sidebar-toggle','activity-notes','sequential-records','settings-link']);
  assert.deepEqual(await evaluate('[...document.querySelectorAll(".day")].map(x=>x.dataset.date)'),
    ['2026-10-26','2026-10-27','2026-10-28','2026-10-29','2026-10-30','2026-10-31','2026-11-01']);
  assert.equal(await evaluate('document.querySelector(".day[aria-current=date]").dataset.date'), day);
  assert.equal(await evaluate('document.querySelectorAll(".coverage-mini svg").length'), 14);
  assert.ok(await evaluate('!document.querySelector(".coverage-mini :is(text,title,line)")'));
  assert.ok(await evaluate('!document.getElementById("reader").textContent.includes("已替代活动")'));
  assert.deepEqual(bundles, ['/results/module-assets/activity_notes/activity-notes.js']);
  const timelineLayout = () => evaluate(`(() => {
    const rect = e => e.getBoundingClientRect();
    const cards = [...document.querySelectorAll('.timeline-list > .feed-activity')];
    const flat = ['.reading-date','.reading-head','.feed-activity','.axis-marker','.timeline-list'].every(sel => {
      const css = getComputedStyle(document.querySelector(sel));
      return css.backgroundColor === 'rgba(0, 0, 0, 0)' && css.boxShadow === 'none' &&
        ['borderTopWidth','borderRightWidth','borderBottomWidth','borderLeftWidth'].every(side => css[side] === '0px');
    });
    return {flat, date:rect(document.querySelector('.reading-date')).top, scroll:document.getElementById('reader').scrollTop,
      rows:cards.map(card => {
        const title = card.querySelector('h3'), marker = card.querySelector('.axis-marker'), height = parseFloat(getComputedStyle(title).lineHeight);
        const a = rect(marker), b = rect(title);
        return {aligned:Math.abs(a.top+a.height/2-(b.top+height/2)) < 1, left:a.right <= b.left+1,
          distinct:marker.dataset.activity === card.dataset.activity, top:a.top, time:marker.textContent};
      })};
  })()`);
  const assertAligned = layout => {
    assert.ok(layout.flat, 'date, activity and axis share an unboxed surface');
    assert.ok(layout.rows.length === 4 && layout.rows.every(row => row.aligned && row.left && row.distinct));
    assert.deepEqual(layout.rows.map(row=>row.time), ['05:00','05:00','06:00','18:00']);
  };
  assertAligned(await timelineLayout());
  assert.ok(!reqs.some(r => r.path === '/v1/records/artifact' && r.start === late.start), 'offscreen activity does not prefetch notes');
  const light = await appearance();
  assert.equal(light.scheme, 'light');
  assert.ok(contrast(light.ink, light.panel) >= 4.5 && contrast(light.muted, light.sidebar) >= 4.5);
  await until('!!document.querySelector(".axis-retry")', 'weekly preview error is separate');
  assert.equal(reqs.filter(r=>r.path==='/v1/week-coverage').length, 1);
  denyCoverage = false;
  await click('.axis-retry');
  await until('document.querySelectorAll("#activity-notes-dates .coverage-mini [data-state=ready]").length === 14', 'one response paints the entire week');
  assert.equal(reqs.filter(r=>r.path==='/v1/week-coverage').length, 2);
  assert.equal(reqs.filter(r=>r.path==='/v1/timeline').length, 1, 'only the selected day loads activity bodies');
  assert.ok(!reqs.some(r=>r.path==='/v1/recording-intervals'));
  const chatOnly = '.day[data-date="2026-10-31"]';
  assert.ok(await evaluate(`!!document.querySelector('${chatOnly} .coverage-timeline .coverage-span') && !document.querySelector('${chatOnly} .coverage-activity .coverage-span')`));
  denyNotes = false;
  await click(first + ' .inline-retry');
  await until(`document.querySelectorAll(${JSON.stringify(first+' .note')}).length === 2`, 'two notes after retry');
  assert.ok(!await evaluate(textIn(first,'不应串入的笔记')));
  assert.ok(await evaluate(`!!document.querySelector(${JSON.stringify(first+' .note math msup')})`));
  assert.equal(await evaluate('document.querySelectorAll(".note :is(img,script,a[href],[contenteditable])").length'), 0);
  const beforeScroll = await timelineLayout();
  assertAligned(beforeScroll);
  const pointer = await evaluate(`(() => {
    const mark = document.querySelector('.timeline-list .axis-marker').getBoundingClientRect();
    return {x: mark.left + mark.width/2, y: mark.top + mark.height/2};
  })()`);
  await c.send('Input.dispatchMouseEvent', {type:'mouseWheel', ...pointer, deltaX:0, deltaY:5000});
  await until(textIn(later,'下午的独立笔记'), 'native vertical scrolling reveals the last activity and loads its note');
  await until(`document.querySelector(${JSON.stringify(marker)})?.getAttribute('aria-current') === 'true'`, 'scroll highlights the active marker');
  const afterScroll = await timelineLayout();
  assertAligned(afterScroll);
  const delta = afterScroll.scroll - beforeScroll.scroll;
  assert.ok(delta > 100);
  assert.ok(Math.abs(beforeScroll.date - afterScroll.date - delta) < 1);
  assert.ok(afterScroll.rows.every((row,i) => Math.abs(beforeScroll.rows[i].top-row.top-delta) < 1));
  assert.equal(await evaluate('scrollY'), 0);
  await evaluate('document.getElementById("reader").scrollTop = 0');
  await evaluate(`document.querySelector(${JSON.stringify(marker)}).dispatchEvent(new MouseEvent('click',{bubbles:true,cancelable:true,button:0}))`);
  await until(`document.activeElement.matches(${JSON.stringify(later)}) && location.search.includes('activity=${lateId}')`, 'marker links to its activity');
  // Focus and URL arrive before the new view finishes its lazy note read.
  // Wait for the note itself; absence of a status element also matches a stale DOM.
  await until(textIn(later + ' .note', '下午的独立笔记'), 'focused activity note rendered');
  const reading = () => evaluate('({width:document.getElementById("reader-pane").offsetWidth, scroll:document.getElementById("reader").scrollTop})');
  const before = await reading(), count = reqs.length;
  await setScheme('dark');
  await until('getComputedStyle(document.querySelector("#activity-notes-previous")).colorScheme === "dark"', 'live dark appearance');
  const dark = await appearance();
  assert.notEqual(dark.panel, light.panel);
  assert.ok(contrast(dark.ink, dark.panel) >= 4.5 && contrast(dark.muted, dark.sidebar) >= 4.5);
  const address = await evaluate('location.href');
  const sidebar = 'document.getElementById("week-sidebar")';
  const sidebarEnd = (open) => `getComputedStyle(${sidebar}.parentElement).visibility === '${open?'visible':'hidden'}' && ${sidebar}.getAnimations().length === 0`;
  const animated = (control, property, owner) => evaluate(`(() => {
    const node = document.querySelector(${JSON.stringify(owner)});
    getComputedStyle(node).getPropertyValue(${JSON.stringify(property)});
    document.querySelector(${JSON.stringify(control)}).click();
    getComputedStyle(node).getPropertyValue(${JSON.stringify(property)});
    const transition = node.getAnimations().find(a=>a.transitionProperty===${JSON.stringify(property)});
    return !!transition && transition.effect.getTiming().duration > 0;
  })()`);
  const weekSettled = '!document.querySelector(".week-outgoing") && !document.querySelector(".days").getAnimations().length';
  const weekMotion = async (prefix, direction) => {
    const control = prefix + '-' + direction;
    await evaluate(`(() => { const button = document.getElementById(${JSON.stringify(control)}); button.focus(); button.click(); })()`);
    return evaluate(`(() => {
      const list = document.querySelector('.week-pages > .days');
      const old = document.querySelector('.week-outgoing');
      const frames = n => n?.getAnimations()[0]?.effect.getKeyframes().map(f=>f.transform) || [];
      return {enter:frames(list), exit:frames(old), hidden:old ? old.inert && old.getAttribute('aria-hidden')==='true' && !old.querySelector('[id]') : false,
        days:list.children.length, oldDays:old?.children.length ?? 0, focus:document.activeElement.id};
    })()`);
  };
  const assertWeekMotion = async (control, direction, prefix = 'activity-notes') => {
    assert.deepEqual(await weekMotion(prefix,control), {enter:[`translateX(${direction*100}%)`,'translateX(0%)'],
      exit:['translateX(0%)',`translateX(${-direction*100}%)`],hidden:true,days:7,oldDays:7,focus:prefix+'-'+control});
  };
  await evaluate(`${sidebar}.querySelector('button').focus()`);
  assert.ok(await animated('#sidebar-toggle','grid-template-columns','#board'));
  assert.ok(await evaluate(`${sidebar}.inert && document.activeElement.id==='sidebar-toggle'`));
  await until(sidebarEnd(false), 'desktop sidebar slides closed');
  assert.ok((await reading()).width > before.width + 190);
  assert.ok(await animated(activityTab,'grid-template-columns','#board'));
  await until(sidebarEnd(true), 'desktop sidebar slides open');
  await until(`document.getElementById('reader-pane').offsetWidth === ${before.width}`, 'desktop reading width restored');
  assert.equal(await evaluate('location.href'), address);
  assert.equal(reqs.length, count);
  await setMotion('reduce');
  await until('matchMedia("(prefers-reduced-motion: reduce)").matches', 'reduced motion');
  assert.equal(await animated('#sidebar-toggle','grid-template-columns','#board'), false);
  assert.ok(await evaluate(sidebarEnd(false)));
  assert.equal(await animated(activityTab,'transform','#week-sidebar'), false);
  assert.ok(await evaluate(sidebarEnd(true)));
  assert.deepEqual(await weekMotion('activity-notes','next'), {enter:[],exit:[],hidden:false,days:7,oldDays:0,focus:'activity-notes-next'});
  await until('location.search === "?week=2026-11-02"', 'week switches instantly with reduced motion');
  await setMotion('no-preference');
  await assertWeekMotion('previous', -1);
  await until(weekSettled, 'desktop previous-week animation settles');
  await go(`/results/?date=${day}&activity=${id}&version=1`);
  await until(textIn('.linked-activity','正在阅读历史版本'), 'old deep link still works');
  assert.ok(await evaluate('!!document.querySelector(".linked-activity .warning a") && !document.querySelector(".linked-activity .note")'));
  await c.send('Emulation.setDeviceMetricsOverride', {width:390,height:500,deviceScaleFactor:1,mobile:true});
  await until('document.getElementById("week-sidebar").inert && document.documentElement.scrollWidth <= innerWidth', 'mobile reading area');
  await until(sidebarEnd(false), 'sidebar settles after changing viewport');
  await until('document.querySelectorAll(".timeline-list .axis-marker").length === 4', 'mobile timeline loaded');
  assertAligned(await timelineLayout());
  assert.ok(await animated('#sidebar-toggle','transform','#week-sidebar'));
  assert.ok(await evaluate('!document.getElementById("week-sidebar").inert && document.getElementById("reader-pane").inert'));
  await until(sidebarEnd(true), 'mobile drawer slides open');
  await c.send('Input.dispatchKeyEvent', {type:'keyDown', key:'Escape', code:'Escape', windowsVirtualKeyCode:27});
  await until('document.getElementById("week-sidebar").inert && !document.getElementById("reader-pane").inert && document.activeElement.id === "sidebar-toggle"', 'Escape returns to reading');
  await until(sidebarEnd(false), 'mobile drawer slides closed');
  await evaluate(toggle);
  await until(sidebarEnd(true), 'mobile drawer ready to change weeks');
  await assertWeekMotion('next', 1);
  await assertWeekMotion('previous', -1);
  assert.ok(await evaluate('document.querySelectorAll(".week-outgoing").length === 1'));
  await assertWeekMotion('next', 1);
  await until(`location.search === "?week=2026-11-02" && (${weekSettled})`, 'rapid mobile week changes settle on the latest week');
  assert.equal(await evaluate('document.querySelector(".day[aria-current=date]").dataset.date'), '2026-11-02');
  await assertWeekMotion('previous', -1);
  await until('location.search === "?week=2026-10-26"', 'previous week');
  await evaluate(`document.querySelector('.day[data-date="2026-10-30"]').focus()`);
  await c.send('Input.dispatchKeyEvent', {type:'keyDown', key:'Enter', code:'Enter', windowsVirtualKeyCode:13});
  await until(`location.search === '?date=2026-10-30' && document.getElementById('week-sidebar').inert && ${textIn('#reader','该日暂无可见活动')}`, 'keyboard opens empty date');
  assert.equal(await evaluate('document.activeElement.id'), 'reader');
  await setScheme('light');
  await until('getComputedStyle(document.querySelector("#activity-notes-previous")).colorScheme === "light"', 'mobile returns to light');
  await go('/results/?date=' + day);
  await until(textIn(first,'新版预算会议'), 'activity tab before switching');
  await go(`/results/?view=module&item=sequential-records&date=${day}`);
  const renderedEvents = () => evaluate(`[...document.querySelectorAll('.source-event')].map(e=>[e.dataset.source,e.querySelector('time').textContent])`);
  await until('document.querySelectorAll(".source-event").length === 6', 'all-source chronological merge');
  assert.deepEqual(await renderedEvents(), [['legacy-ear','04:00'],['librechat','05:00'],['legacy-ear','06:00'],['librechat','08:00'],['librechat','09:00'],['native-ear','10:00']]);
  assert.ok(await evaluate(`document.querySelector(${JSON.stringify(streamTab)}).getAttribute('aria-current') === 'page' && document.getElementById('results-module-list-heading').textContent === '时序记录'`));
  assert.equal(bundles.at(-1), '/results/module-assets/sequential_records/sequential-records.js');
  assert.equal(await evaluate('document.querySelector("[data-kind=chat_message] .md strong").textContent'), '消息正文');
  const mathSummary = await evaluate(`(() => {
    const node = document.querySelector('[data-kind=chat_message] .md');
    return {inline:node.querySelectorAll('math[display=inline],math:not([display])').length,
      display:node.querySelectorAll('.md-math-block math[display=block]').length,
      square:!!node.querySelector('strong math msubsup'), fraction:!!node.querySelector('math mtable mfrac'),
      sum:!!node.querySelector('math munderover'), root:!!node.querySelector('math msqrt'),
      safe:!node.querySelector('math [href],math [src],math [style],math annotation-xml,math img,math svg'),
      code:[...node.querySelectorAll('code')].some(c=>c.textContent==='$not_math$'&&!c.querySelector('math')),
      text:node.textContent};
  })()`);
  assert.equal(mathSummary.inline, 2);
  assert.equal(mathSummary.display, 2);
  assert.ok(mathSummary.square && mathSummary.fraction && mathSummary.sum && mathSummary.root && mathSummary.safe && mathSummary.code);
  assert.ok(mathSummary.text.includes('$5 和 $10') && mathSummary.text.includes('$x$'));
  assert.ok(mathSummary.text.includes(String.raw`$\notarealcommand{x}$`) && mathSummary.text.includes(String.raw`$\includegraphics{https://tracker.example/math.svg}$`));
  assert.equal(await evaluate('document.querySelectorAll("[data-kind=chat_message] .md li").length'), 2);
  assert.ok(await evaluate('!!document.querySelector("[data-kind=chat_message] .md pre code") && !document.querySelector(".source-event :is(img,a[href],script)")'));
  assert.equal(await evaluate('document.querySelector("[data-kind=transcript_segment] .event-text").tagName'), 'P');
  const density = () => evaluate(`(() => {
    const event = document.querySelector('.source-event[data-kind=audio_ref]');
    const {top} = event.querySelector('h3').getBoundingClientRect();
    const meta = event.querySelector('.event-meta').getBoundingClientRect();
    return {height:event.offsetHeight, inline:Math.abs(meta.top-top)<8, noOverflow:document.documentElement.scrollWidth<=innerWidth};
  })()`);
  const compactMobile = await density();
  assert.ok(compactMobile.height <= 42 && compactMobile.inline && compactMobile.noOverflow);
  await c.send('Emulation.setDeviceMetricsOverride', {width:1280,height:580,deviceScaleFactor:1,mobile:false});
  assert.deepEqual(await density(), compactMobile);
  await c.send('Emulation.setDeviceMetricsOverride', {width:390,height:500,deviceScaleFactor:1,mobile:true});
  assert.ok(reqs.some(r=>r.cursor==='audio-next'));
  await evaluate(toggle);
  await until('document.getElementById("sequential-records-source") !== null && !document.getElementById("week-sidebar").inert', 'source selector in mobile sidebar');
  const filter = source => evaluate(`(() => { const s=document.getElementById('sequential-records-source'); s.value=${JSON.stringify(source)}; s.dispatchEvent(new Event('change',{bubbles:true})); })()`);
  const beforeChat = reqs.length;
  await filter('librechat');
  await until('document.querySelectorAll(".source-event").length === 3 && document.getElementById("week-sidebar").inert', 'LibreChat only');
  assert.ok((await renderedEvents()).every(r=>r[0]==='librechat'));
  assert.ok(reqs.slice(beforeChat).filter(r=>r.path==='/v1/source-timeline').every(r=>r.source==='librechat' && r.kind.startsWith('chat_')));
  await evaluate(toggle);
  const beforeOld = reqs.length;
  await filter('legacy-ear');
  await until('document.querySelectorAll(".source-event").length === 2 && document.getElementById("week-sidebar").inert', 'legacy Ear only');
  assert.ok((await renderedEvents()).every(r=>r[0]==='legacy-ear'));
  assert.ok(reqs.slice(beforeOld).filter(r=>r.path==='/v1/source-timeline').every(r=>r.source==='legacy-ear' && !r.kind.startsWith('chat_')));
  await evaluate(toggle);
  await until(sidebarEnd(true), 'timeline drawer ready');
  await assertWeekMotion('next', 1, 'sequential-records');
  await until('location.search.includes("week=2026-11-02") && location.search.includes("source=legacy-ear")', 'timeline week navigation keeps filter');
  await assertWeekMotion('previous', -1, 'sequential-records');
  await click('.day[data-date="2026-10-29"]');
  await until('document.querySelectorAll(".source-event").length === 2', 'filtered date opens by click');
  await evaluate(`history.pushState({}, '', '/results/?date=${day}'); dispatchEvent(new PopStateEvent('popstate'));`);
  await until('document.querySelector(".timeline-list > .feed-activity") !== null', 'return to manifest home');
  await click(streamTab);
  await until('document.querySelectorAll(".source-event[data-source=legacy-ear]").length === 2', 'filter survives switching back');
  const countEvents = () => evaluate('document.querySelectorAll(".source-event").length');
  const timelineRequests = (day, cursor) => reqs.filter(r => r.path === '/v1/source-timeline' && r.start.startsWith(day) && (cursor === undefined || r.cursor === cursor));
  const tailButtons = '.event-list + .daily-state button';
  const noLoadButton = async () => {
    assert.ok(!await evaluate(`document.querySelector(${JSON.stringify(tailButtons)})`));
  };
  await go(`/results/?date=${longDay}&view=module&item=sequential-records&source=legacy-ear`);
  await until('document.querySelectorAll(".source-event").length === 24 && !document.querySelector(".event-list + .daily-state [role=status]")', 'first screen loaded');
  await noLoadButton();
  assert.equal(timelineRequests(longDay, '32').length, 0, 'do not fetch the next batch before reaching the bottom');
  const toBottom = () => evaluate('document.getElementById("reader").scrollTop = document.getElementById("reader").scrollHeight');
  await toBottom();
  await until(textIn('.event-list + .daily-state','读取时间线失败'), 'scroll fetches the next page and surfaces the simulated error');
  const atFailure = await countEvents();
  assert.equal(atFailure, 32);
  assert.equal(timelineRequests(longDay, '32').length, 1);
  await toBottom(); await sleep(100);
  assert.equal(timelineRequests(longDay, '32').length, 1, 'failure is not automatically retried');
  assert.equal(await evaluate(`document.querySelector(${JSON.stringify(tailButtons)}).textContent`), '重试读取');
  pauseNext = false;
  await click(tailButtons);
  await until('document.querySelectorAll(".source-event").length === 52', 'retry preserves position and adds the remaining rows');
  await toBottom(); await sleep(100);
  assert.equal(timelineRequests(longDay, '32').length, 2);
  assert.equal(timelineRequests(longDay, '48').length, 1);
  await noLoadButton();
  const stamps = await evaluate('[...document.querySelectorAll(".source-event time")].map(t=>t.dateTime)');
  assert.deepEqual(stamps, streamEvents.map(e=>e.start));
  await go(`/results/?date=${sparseDay}&view=module&item=sequential-records&source=legacy-ear`);
  await until(`location.search.includes('${sparseDay}') && document.querySelectorAll('.source-event').length===1 && !document.querySelector('.event-list + .daily-state [role=status]')`, 'auto-fill continues through filtered empty batches and a short screen');
  await noLoadButton();
  assert.deepEqual(timelineRequests(sparseDay).filter(r=>r.kind==='audio_ref').map(r=>r.cursor), [null,'1','2','3','4','5']);
  noAuth = false;
  await go('/results/?date='+day+'&activity='+id);
  await until('document.querySelector("#connect-form")?.hidden === false && !document.querySelector("#connection").hidden', 'authenticated-mode form');
  await evaluate(`document.querySelector('#token').value=${JSON.stringify(token)};document.querySelector('#connect-form').requestSubmit()`);
  await until(`document.querySelectorAll(${JSON.stringify(first+' .note')}).length === 2`, 'Bearer-mode deep link');
  assert.ok(reqs.some(r => r.auth && r.path === '/v1/timeline'));
  const beforeRestore = reqs.length;
  await evaluate(`dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}));
    dispatchEvent(new PageTransitionEvent('pageshow',{persisted:true})); true`);
  await until('!document.getElementById("connect-form").hidden', 'BFCache restore requires a fresh token');
  assert.equal(await evaluate('document.getElementById("token").value'), '');
  assert.ok(!reqs.slice(beforeRestore).some(r => r.auth));
  assert.ok(!reqs.some(r => r.path === '/v1/module-center'));
  assert.ok(reqs.every(r => r.method === 'GET' && !/transcript_segment|source-evidence|\/history/.test(r.path)));
  assert.equal(await evaluate('localStorage.length + sessionStorage.length'), 0);
  assert.deepEqual(external, []);
  assert.deepEqual(errors, []);
  t.diagnostic(`Actual Chromium, synthetic data, desktop and mobile 390px; ${reqs.length} GET requests; no external requests or browser errors.`);
});

test('module center browser: settings, optional upload and independent writes; installed apps do not control the shell',
  {skip: process.env.EAR_WORKSPACE_BROWSER !== '1', timeout: 30000}, async t => {
  let libre = {id: 'fixture_decoder', category: 'preprocessing', enabled: false, revision: 1, state: 'stopped', pending: false};
  let legacy = {id: 'fixture_import', category: 'collection', enabled: true, revision: 6, state: 'manual', pending: false};
  let upload = {id: 'recording_upload', category: 'preprocessing', enabled: false, revision: 9, state: 'stopped', pending: false};
  Object.assign(libre, {name: '合成 预处理', description: '聊天输入', version: null, frontend: null});
  const applications = appViews.map(({id,category,frontend}) => ({id,category,frontend,
    name:frontend.label,description:'来自安装清单',version:null,manageable:false,
    enabled:null,revision:null,state:'unknown',pending:false}));
  const collect = {id: 'fixture_capture', category: 'collection', name: '合成 采集', description: '只读取材',
    enabled: null, revision: null, state: 'unknown', pending: false, manageable: false, version: null, frontend: null};
  Object.assign(legacy, {name: '合成导入', description: '手动导入', version: null, frontend: null});
  Object.assign(upload, {name: '网页录音上传', description: '仅接收网页上传的录音，不进行转写。', version: null,
    frontend: {label: '打开录音上传', path: '/recording-upload/', view_id: 'recording', assets:['recording-view.css','recording.js','recording-view.js']}});
  const externalPlugin = {...applications[0], id: 'external_reports', name: '外部报表', external: true,
    installed: true, has_view: true, enabled: false, state: 'running'};
  const adminToken = 'T'.repeat(43);
  let origin, advertised = false, uploadConfigured = false, requireBearer = false, polls = 0;
  const writes = [], errors = [], external = [], bearerRequests = [];
  let moduleReads = 0;
  const files = {'/settings/': 'model-settings.html', '/settings/settings.js': 'settings.js',
    '/settings/model-settings.js': 'model-settings.js', '/settings/model-settings.css': 'model-settings.css', '/modules/': 'module-center.html', '/modules/module-center.css': 'module-center.css',
    '/modules/module-center.js': 'module-center.js', '/results/results.js': 'results.js', '/model-settings/model-settings.js': 'model-settings.js', '/results/results-settings.js': 'results-settings.js', '/results/module-center.js': 'module-center.js', '/results/results.css': 'results.css',
    '/results/katex.min.js': 'katex.min.js', '/workspace/workspace.js': 'workspace.js'};
  const server = http.createServer(async (req, res) => {
    const {pathname} = fixtureUrl(req);
    if (req.headers.authorization) bearerRequests.push([req.method, req.url, req.headers.authorization]);
    const send = (status, value, type) => {
      res.writeHead(status, {'Content-Type': type || 'application/json', ...HEADERS});
      res.end(type ? value : JSON.stringify(value));
    };
    if (pathname === '/modules/') {
      res.writeHead(307, {Location:'/results/?view=settings&item=preprocessing-modules', ...HEADERS});
      return res.end();
    }
    let file = files[pathname] || MODULE_ASSETS.get(pathname);
    if (pathname === '/results/') file = 'results.html';
    if (pathname === '/v1/recording-uploads') return send(200,{enabled:upload.enabled,processing:false,items:[]});
    if (file) return send(200, fs.readFileSync(path.resolve(STATIC, file)), file.endsWith('.html') ? 'text/html; charset=utf-8' : file.endsWith('.js') ? 'text/javascript; charset=utf-8' : 'text/css');
    if (pathname === '/v1/settings/navigation') return send(200, {groups: [
      {id:'core',label:'核心',items:[{id:'model-gateway',label:'大模型调用'},
        ...(advertised ? [{id:'collection-modules',label:'采集渠道管理'},{id:'preprocessing-modules',label:'预处理模块管理'},{id:'application-modules',label:'应用管理'}] : [])]}
    ]});
    if (pathname === '/v1/settings/model') return send(200, {model: 'synthetic-model', revision: 1});
    if (pathname === '/v1/session') return send(200, {test_no_auth: !requireBearer, test_no_auth_model_settings: !requireBearer, ...(advertised ? {module_center: true} : {})});
    if (pathname === '/v1/web-views') return send(200, {modules:[...appViews, ...(uploadConfigured ? [upload] : [])]});
    if (pathname === '/v1/source-timeline' || pathname === '/v1/timeline') return send(200, {items: [], next_cursor: null});
    if (req.method === 'GET' && pathname === '/v1/module-center') {
      moduleReads++;
      if (requireBearer) return req.headers.authorization === `Bearer ${adminToken}`
        ? send(200, {modules: [externalPlugin]}) : send(401, {});
      if (libre.pending && ++polls === 2) libre = {...libre, pending: false, state: 'running'};
      return send(200, {modules: [libre, ...applications, legacy, collect, ...(uploadConfigured ? [upload] : [])]});
    }
    const target = [libre, legacy, ...(uploadConfigured ? [upload] : [])]
      .find(item => pathname === `/v1/module-center/${item.id}`);
    if (req.method === 'PUT' && target) {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      const body = JSON.parse(Buffer.concat(chunks));
      writes.push({pathname, body, origin: req.headers.origin, auth: req.headers.authorization});
      if (req.headers.origin !== origin || req.headers.authorization) return send(403, {});
      if (body.expected_revision !== target.revision) return send(409, {});
      const next = {...target, enabled: body.enabled, revision: target.revision + 1, state: body.enabled ? (target.id === 'fixture_import' ? 'manual' : 'running') : 'stopped'};
      if (target.id === 'fixture_decoder') libre = {...next, state: 'starting', pending: true};
      if (target.id === 'fixture_import') legacy = next;
      if (target.id === 'recording_upload') upload = next;
      return send(200, target.id === 'fixture_decoder' ? libre : next);
    }
    send(404, {code: 'not_found'});
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { server.close(); server.closeAllConnections(); });
  origin = 'http://127.0.0.1:' + server.address().port;
  const cache = path.join(os.homedir(), '.cache/ms-playwright');
  const chrome = process.env.EAR_CHROME || path.join(cache, fs.readdirSync(cache).filter(n => n.startsWith('chromium_headless_shell')).sort().pop(), 'chrome-headless-shell-linux64/chrome-headless-shell');
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'ear-modules-browser-'));
  const proc = spawn(chrome, ['--no-sandbox', '--disable-gpu', '--disable-background-networking', '--disable-component-update', '--disable-sync', '--no-first-run', '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'], {stdio: ['ignore', 'ignore', 'pipe']});
  const exited = new Promise(resolve => { proc.once('exit', resolve); proc.once('error', resolve); });
  t.after(async () => { proc.kill(); await exited; fs.rmSync(profile, {recursive: true, force: true}); });
  const debug = await new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(Error('Chromium startup timeout')), 10000);
    proc.once('error', error => { clearTimeout(timeout); reject(error); });
    proc.stderr.on('data', chunk => {
      const port = /DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/.exec(String(chunk));
      if (port) { clearTimeout(timeout); resolve(port[1]); }
    });
  });
  const targets = await (await fetch(`http://127.0.0.1:${debug}/json`)).json();
  const c = cdp(targets.find(x => x.type === 'page').webSocketDebuggerUrl);
  await c.ready;
  t.after(() => c.close());
  c.on(event => {
    if (event.method === 'Runtime.exceptionThrown') errors.push(event.params.exceptionDetails.text);
    if (event.method === 'Log.entryAdded' && /Content Security Policy|Refused to/.test(event.params.entry.text)) errors.push(event.params.entry.text);
    if (event.method === 'Network.requestWillBeSent' && /^https?:/.test(event.params.request.url) && !event.params.request.url.startsWith(origin + '/')) external.push(event.params.request.url);
  });
  for (const domain of ['Page', 'Runtime', 'Log', 'Network']) await c.send(domain + '.enable');
  const evaluate = async expression => {
    const r = await c.send('Runtime.evaluate', {expression, returnByValue: true});
    assert.equal(r.exceptionDetails, undefined, JSON.stringify(r.exceptionDetails));
    return r.result.value;
  };
  const until = async (expression, description) => {
    for (let i = 0; i < 140; i++) { if (await evaluate(expression)) return; await sleep(40); }
    assert.fail(description);
  };
  const go = pathname => c.send('Page.navigate', {url: origin + pathname});
  await c.send('Emulation.setDeviceMetricsOverride', {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
  await go('/results/?date=2026-10-29');
  await until('document.querySelector(".web-reader-feed") !== null', 'manifest home mounts without module center');
  assert.equal(await evaluate('document.querySelector("#module-center-link")'), null);
  await evaluate('window.sameDocument = document.getElementById("board"); true');
  await evaluate('document.querySelector("#settings-link").click()');
  await until('location.pathname === "/results/" && new URLSearchParams(location.search).get("view") === "settings" && document.querySelector("#results-settings-nav a[aria-current]")?.textContent === "大模型调用"', 'settings opens in the existing sidebar');
  await until('document.querySelector("#results-model-saved-model")?.textContent === "synthetic-model"', 'existing model form loads inside the results pane');
  assert.equal(await evaluate('window.sameDocument === document.getElementById("board")'), true);
  assert.equal(await evaluate('document.querySelector("#results-feed").hidden && !document.querySelector("#results-settings-content").hidden'), true);
  assert.equal(await evaluate('document.querySelector("#sidebar-toggle").getAttribute("aria-expanded")'), 'true');
  assert.equal(await evaluate('document.querySelectorAll("#results-settings-nav a").length'), 1);
  await evaluate('document.querySelector("#results-settings-nav a").click()');
  assert.equal(await evaluate('new URLSearchParams(location.search).get("item")'), 'model-gateway');
  assert.equal(await evaluate('document.querySelector("#sidebar-toggle").getAttribute("aria-expanded")'), 'false');
  assert.equal(await evaluate('document.documentElement.scrollWidth === innerWidth'), true);
  await evaluate(`document.querySelector(${JSON.stringify(activityTab)}).click()`);
  await until('location.search === "?date=2026-10-29" && !document.querySelector("#results-feed").hidden', 'results returns to the same date without reload');
  assert.equal(await evaluate('window.sameDocument === document.getElementById("board")'), true);
  await evaluate(`document.querySelector(${JSON.stringify(streamTab)}).click()`);
  await until('new URLSearchParams(location.search).get("item") === "sequential-records"', 'timeline remains available');
  await evaluate('document.querySelector("#settings-link").click()');
  await until('!document.querySelector("#results-settings-content").hidden', 'settings from sequential records');
  await evaluate('history.back(); true');
  await until('new URLSearchParams(location.search).get("item") === "sequential-records" && document.querySelector(".sequential-feed") !== null', 'Back restores the independent application');
  await evaluate('history.forward(); true');
  await until('!document.querySelector("#results-settings-content").hidden && !document.querySelector(".sequential-feed")', 'Forward restores settings and unmounts the application');
  assert.equal(await evaluate('window.sameDocument === document.getElementById("board")'), true);

  advertised = true;
  await go('/results/?date=2026-10-30');
  await until('document.querySelector("#board:not([hidden])") !== null', 'results is ready');
  await evaluate('window.sameDocument = document.getElementById("board"); document.querySelector("#settings-link").click()');
  await until('document.querySelectorAll("#results-settings-nav a").length === 4', 'three management entries');
  assert.equal(moduleReads, 0, 'business discovery never reads management state');
  assert.equal(await evaluate('document.querySelectorAll(".toggle:enabled").length'),0);
  await evaluate('[...document.querySelectorAll("#results-settings-nav a")].find(a => a.textContent === "预处理模块管理").click()');
  await until('location.pathname === "/results/" && new URLSearchParams(location.search).get("item") === "preprocessing-modules" && document.querySelectorAll(".toggle:enabled").length === 1', 'module controls render in the same document');
  assert.equal(await evaluate('window.sameDocument === document.getElementById("board")'), true);
  assert.equal(await evaluate('document.querySelector("#results-model-setting-model-gateway").hidden'), true);
  assert.deepEqual(await evaluate('[...document.querySelectorAll(".module:not([hidden])")].map(row => row.dataset.moduleId)'), ['fixture_decoder']);
  assert.ok(await evaluate('document.querySelector("#settings-module-preprocessing-recording_upload") === null'));
  uploadConfigured = true;
  await evaluate('document.querySelector("#results-preprocessing-modules .toolbar button").click()');
  await until('document.querySelectorAll(".toggle:enabled").length === 2', 'configured upload has a control');
  assert.ok(await evaluate('!document.querySelector("#settings-module-preprocessing-recording_upload").hidden && getComputedStyle(document.querySelector("#settings-module-preprocessing-recording_upload")).display === "grid"'));
  assert.equal(await evaluate('document.querySelector("#settings-module-preprocessing-recording_upload-title").textContent'), '网页录音上传');
  assert.equal(await evaluate('document.querySelector("#settings-module-preprocessing-recording_upload .description").textContent'), '仅接收网页上传的录音，不进行转写。');
  assert.equal(await evaluate('document.querySelector("#settings-module-preprocessing-recording_upload a").getAttribute("href")'), '/results/?view=module&item=recording');
  assert.equal(await evaluate('document.documentElement.scrollWidth === innerWidth'), true);
  const controls = () => evaluate('[...document.querySelectorAll("[data-setting-id]:not([hidden]) .module .toggle")].map(button => button.textContent)');
  assert.equal(await evaluate('document.querySelector("#settings-module-preprocessing-recording_upload .module-view-status").textContent'), '网页视图：可打开');
  assert.deepEqual(await controls(), ['启用', '启用']);
  await go('/recording-upload/');
  await until('document.querySelector("#lane-status")?.textContent.includes("处理已暂停")', 'paused standalone owner viewer');
  assert.ok(await evaluate('document.querySelector("#upload-fields").disabled'));

  await go('/modules/');
  await until('document.querySelectorAll(".toggle:enabled").length === 2', 'return to module center');
  await evaluate('document.querySelector("#settings-module-preprocessing-fixture_decoder .toggle").click()');
  await until('document.querySelector("#settings-module-preprocessing-fixture_decoder .module-switch-status").textContent.includes("等待生效")', 'pending switch status should be visible');
  assert.match(await evaluate('document.querySelector("#settings-module-preprocessing-fixture_decoder .module-status").textContent'), /正在启动/);
  assert.deepEqual(await evaluate('[...document.querySelectorAll(".module .toggle:disabled")].map(button => button.closest(".module").dataset.moduleId)'), ['fixture_decoder']);
  await evaluate('document.querySelector("#settings-module-preprocessing-recording_upload .toggle").click()');
  await until('document.querySelector("#settings-module-preprocessing-recording_upload .module-switch-status").textContent.includes("已启用")', 'upload enables independently');
  assert.deepEqual(await controls(), ['停用', '停用']);
  await until('document.querySelector("#settings-module-preprocessing-fixture_decoder .module-status").textContent.includes("运行中")', 'poll should show settled 合成 state');

  const goCollection = () => evaluate('[...document.querySelectorAll("#results-settings-nav a")].find(a => a.textContent === "采集渠道管理").click()');
  await goCollection();
  await until('!document.querySelector("#results-collection-modules").hidden && document.querySelector("#settings-module-collection-fixture_import .toggle:enabled")', 'collection is listed independently');
  assert.deepEqual(await evaluate('[...document.querySelectorAll("#results-collection-modules .module:not([hidden])")].map(row => row.dataset.moduleId)'), ['fixture_import', 'fixture_capture']);
  assert.equal(await evaluate('document.querySelector("#settings-module-collection-fixture_capture .toggle")'), null);
  assert.equal(await evaluate('document.querySelector("#settings-module-collection-fixture_import .module-status").textContent'), '运行状态：可手动运行');
  assert.equal(await evaluate('document.querySelector("#settings-module-collection-fixture_import .module-view-status").textContent'), '网页视图：未提供');
  await evaluate('document.querySelector("#settings-module-collection-fixture_import .toggle").click()');
  await until('document.querySelector("#settings-module-collection-fixture_import .module-switch-status").textContent.includes("已停用")', 'manual import disables independently');
  assert.deepEqual(await controls(), ['启用']);
  assert.equal(await evaluate('document.documentElement.scrollWidth === innerWidth'), true);

  await go('/results/?date=2026-10-29');
  await until('document.querySelector("#reader")?.textContent.includes("该日暂无可见活动")', 'results still renders with legacy import gated');
  await go('/modules/');
  await until('document.querySelectorAll(".toggle:enabled").length === 2', 'persisted preprocessing states reload');
  assert.deepEqual(await controls(), ['停用', '停用']);
  await goCollection();
  await until('document.querySelector("#settings-module-collection-fixture_import .toggle:enabled")', 'persisted collection states reload');
  assert.deepEqual(await controls(), ['启用']);
  await evaluate('[...document.querySelectorAll("#results-settings-nav a")].find(a => a.textContent === "应用管理").click()');
  await until('!document.querySelector("#results-application-modules").hidden && document.querySelector("#settings-module-application-activity_notes")', 'applications are listed independently');
  assert.ok(await evaluate('document.querySelector("#results-preprocessing-modules").hidden'));
  assert.deepEqual(await evaluate('[...document.querySelectorAll("#results-application-modules .module:not([hidden])")].map(row => row.dataset.moduleId)'), appIds);
  assert.equal(await evaluate('document.querySelectorAll("#results-application-modules .toggle:enabled").length'), 0);
  assert.deepEqual(writes, [
    {pathname: '/v1/module-center/fixture_decoder', body: {enabled: true, expected_revision: 1}, origin, auth: undefined},
    {pathname: '/v1/module-center/recording_upload', body: {enabled: true, expected_revision: 9}, origin, auth: undefined},
    {pathname: '/v1/module-center/fixture_import', body: {enabled: false, expected_revision: 6}, origin, auth: undefined}
  ]);
  assert.deepEqual(bearerRequests, [], 'loopback mode never sends a bearer');
  requireBearer = true;
  const settingsPath = '/results/?view=settings&item=application-modules';
  await go(settingsPath);
  const inApps = selector => `document.querySelector(${JSON.stringify('#results-application-modules ' + selector)})`;
  const authForm = inApps('[data-module-center="connect"]');
  const input = inApps('[data-module-center="token"]');
  const disconnect = inApps('[data-module-center="disconnect"]');
  const report = inApps('[data-module-id="external_reports"]');
  await until(`${authForm} && !${authForm}.hidden`, '401 exposes the admin bearer form');
  assert.equal(await evaluate(`${input}.type`), 'password');
  assert.equal(await evaluate('document.documentElement.scrollWidth === innerWidth'), true);
  const submitBearer = () => evaluate(`${input}.value = ${JSON.stringify(adminToken)}; ${authForm}.requestSubmit()`);
  await submitBearer();
  await until(`${report} !== null`, 'an authenticated read lists the installed external module without a broker');
  assert.equal(await evaluate(`${input}.value`), '');
  assert.match(await evaluate(`${report}.textContent`), /安装状态：已安装[\s\S]*运行状态：运行中（据就绪报告）[\s\S]*数据访问：已停用/);
  assert.equal(await evaluate(`${report}.querySelector('.module-view-status').textContent`), '网页视图：可打开');
  assert.equal(await evaluate(`${report}.querySelector('.toggle')`), null);
  assert.equal(await evaluate(`location.pathname + location.search`), settingsPath);
  assert.equal(await evaluate(`JSON.stringify([localStorage, sessionStorage]).includes(${JSON.stringify(adminToken)})`), false);
  await evaluate(`${disconnect}.click()`);
  assert.equal(await evaluate(`${report} === null && !${authForm}.hidden`), true);
  await submitBearer();
  await until(`${report} !== null`, 'manual reconnect works');
  await goCollection();
  await until('document.querySelector("#results-collection-modules [data-module-center=connect]:not([hidden])") !== null',
    'switching panels requires a separate bearer');
  await evaluate('[...document.querySelectorAll("#results-settings-nav a")].find(a => a.textContent === "应用管理").click()');
  await until(`${report} === null && !${authForm}.hidden`, 'leaving the application panel cleared its bearer');
  assert.deepEqual(bearerRequests, Array.from({length: 2}, () => ['GET', '/v1/module-center', `Bearer ${adminToken}`]));
  assert.deepEqual(external, []);
  assert.deepEqual(errors, []);
});

test('bundled browser: explicit GPS preview and confirmation, owner lists, pinned views, and confirmed recording results',
  {skip:process.env.EAR_WORKSPACE_BROWSER!=='1',timeout:60000}, async t => {
  const gps = '/v1/location-uploads', audio = '/v1/recording-uploads';
  const batch = mock.id('gps',3), job = mock.id('audio',7), published = mock.id('audio',5);
  const stamp = '1999-01-02T03:04:05Z', point = {sampled_at:stamp,latitude:0,longitude:1};
  const raw = `{"points": [${JSON.stringify(point)}]}\n`;
  const requests = [], assetRequests = [], violations = [], token = 'B'.repeat(43);
  let accepted = false, audioSent = false, exposedResult = false, enabled = true, processing = false, authored = false, origin;
  let moduleCenter = true, missingLocationAsset = false;
  let audioFailure = 0, audioBlocked = false;
  const assets = new Map([
    ['/results/','results.html'],['/results/results.js','results.js'],['/results/results.css','results.css'],
    ['/results/katex.min.js','katex.min.js'],['/results/results-settings.js','results-settings.js'],
    ['/results/module-center.js','module-center.js'],['/model-settings/model-settings.js','model-settings.js'],
    ['/workspace/workspace.js','workspace.js']
  ]);
  const server = http.createServer(async (req,res) => {
    const {pathname,searchParams} = fixtureUrl(req);
    if (pathname === '/results/module-assets/report_example/report.js') {
      res.writeHead(200,{'Content-Type':'text/javascript',...HEADERS});
      return res.end(`window.EarWebModules.register('report-example', {mount({reader,sidebar}) {
        reader.textContent = '示例模块的专用主区'; sidebar.textContent = '示例模块的专用侧栏';
      }});`);
    }
    const asset = assets.get(pathname) || MODULE_ASSETS.get(pathname);
    if (asset) {
      assetRequests.push(pathname);
      const mime = asset.endsWith('.css') ? 'text/css' : asset.endsWith('.js') ? 'text/javascript' : 'text/html';
      if (missingLocationAsset && pathname === '/results/module-assets/location_upload/location-view.js') {
        res.writeHead(404,{'Content-Type':mime,...HEADERS}); return res.end();
      }
      res.writeHead(200,{'Content-Type':mime+'; charset=utf-8',...HEADERS});
      return res.end(fs.readFileSync(path.resolve(STATIC,asset)));
    }
    const send = (status,value) => {res.writeHead(status,{'Content-Type':'application/json',...HEADERS});res.end(JSON.stringify(value));};
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = Buffer.concat(chunks).toString();
    requests.push({method:req.method,url:req.url,headers:req.headers,body});
    if (pathname === '/v1/session') return send(200,{test_no_auth:!authored,module_center:moduleCenter,recording_upload:enabled});
    if (pathname === '/v1/web-views') return send(200,{modules:[
      ...appViews,
      {id:'location_upload',frontend:{label:'位置上传',view_id:'location',rail_icon:'pin',path:'//network.invalid/remote.js',assets:['location-view.css','location-view.js']}},
      {id:'recording_upload',frontend:{label:'录音上传',view_id:'recording',rail_icon:'microphone',path:'/recording-upload/',assets:['recording-view.css','recording.js','recording-view.js']}},
      {id:'report_example',category:'collection',frontend:{label:'示例应用',view_id:'report-example',assets:['report.js']}},
      {id:'other',frontend:{label:'无效示例',view_id:'other',assets:['//network.invalid/other.js']}}
    ]});
    if (authored && req.headers.authorization !== 'Bearer '+token) return send(401,{});
    if (pathname === '/v1/timeline') return send(200,{items:[],next_cursor:null});
    if (pathname === '/v1/settings/navigation') return send(200,{groups:[]});
    if (req.method === 'POST') {
      if (req.headers.origin !== origin) return send(403,{});
      if (pathname === gps+'/preview') return send(200,{point_count:1,points:[point]});
      if (pathname === gps && req.headers['x-location-upload-confirm'] === 'true') {
        accepted = true; return send(202,{id:batch,state:'accepted',point_count:1});
      }
      if (pathname === audio) {
        if (audioFailure === 'no-receipt') return;
        if (audioFailure === 'trial-full') return send(507,{code:'recording_trial_storage_full'});
        if (audioFailure) return send(audioFailure,{});
        audioSent = true; return send(202,{id:job,duplicate:false,state:'queued'});
      }
      return send(422,{});
    }
    if (pathname === gps) return send(200,{enabled,items:accepted?[{id:batch,state:'accepted',point_count:1,received_at:stamp}]:[]});
    if (pathname === gps+'/'+batch && accepted) return send(200,{id:batch,state:'accepted',point_count:1,points:[{...point,place_label:null}]});
    const state = audioBlocked ? 'blocked' : exposedResult ? 'succeeded' : 'queued';
    if (pathname === audio) return send(200,{enabled,processing,items:audioSent?[{id:job,state,created_at:stamp}]:[]});
    if (pathname === audio+'/'+job && audioSent) return send(200,{id:job,state,attempts:0,error:audioBlocked ? 'commit_unknown' : null});
    if (pathname === audio+'/'+job+'/result' && exposedResult) {
      if (exposedResult === 'unconfirmed') return send(404,{});
      const interval = {start:stamp,end:stamp};
      const next = searchParams.get('cursor') === 'next';
      const metadata = {recording:{start:stamp,end:'1999-01-02T03:04:08Z',id:published},
        recognition_gaps:[['1999-01-02T03:04:06Z','1999-01-02T03:04:06.500000Z']]};
      const transcript = {items:[{...interval,id:mock.id('transcript',next ? 2:1),text:next?'第二页':'<img src="//network.invalid/p">',
        speaker:{label:'未知说话人',local_id:mock.id('speaker',1),person_id:null}}],next_cursor:next?null:'next'};
      return send(200,next?{...metadata,transcript}:{...metadata,transcript,ambient:{items:[],next_cursor:null}});
    }
    send(404,{});
  });
  // Isolate UI behavior from Chromium's connection-level retries of HTTP 408.
  server.maxRequestsPerSocket = 1;
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  t.after(() => {server.close();server.closeAllConnections();});
  origin = 'http://127.0.0.1:'+server.address().port;
  const cache = path.join(os.homedir(),'.cache/ms-playwright');
  const chrome = process.env.EAR_CHROME || path.join(cache,fs.readdirSync(cache).filter(n=>n.startsWith('chromium_headless_shell')).sort().pop(),'chrome-headless-shell-linux64/chrome-headless-shell');
  const profile = fs.mkdtempSync(path.join(os.tmpdir(),'ear-bundled-browser-'));
  const proc = spawn(chrome,['--no-sandbox','--disable-gpu','--disable-background-networking','--disable-component-update','--disable-sync','--no-first-run','--remote-debugging-address=127.0.0.1','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],{stdio:['ignore','ignore','pipe']});
  const exited = new Promise(resolve => {proc.once('exit',resolve);proc.once('error',resolve);});
  t.after(async () => {proc.kill();await exited;fs.rmSync(profile,{recursive:true,force:true});});
  const port = await new Promise((resolve,reject) => {
    const startup = setTimeout(()=>reject(Error('Chromium startup timeout')),10000);
    proc.once('error',error=>{clearTimeout(startup);reject(error);});
    proc.stderr.on('data',chunk=>{const match=/DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/.exec(String(chunk));if(match){clearTimeout(startup);resolve(match[1]);}});
  });
  const c = cdp((await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find(x=>x.type==='page').webSocketDebuggerUrl);
  await c.ready;
  t.after(()=>c.close());
  c.on(({method,params})=>{
    if (method === 'Runtime.exceptionThrown' || (method === 'Log.entryAdded' && /Content Security Policy|Refused to/.test(params.entry.text))) violations.push(method);
    if (method === 'Network.requestWillBeSent' && /^https?:/.test(params.request.url) && !params.request.url.startsWith(origin+'/')) violations.push(params.request.url);
  });
  for (const domain of ['Page','Runtime','Log','Network']) await c.send(domain+'.enable');
  const evalIn = async expression => {
    const reply = await c.send('Runtime.evaluate',{expression,returnByValue:true});
    assert.equal(reply.exceptionDetails,undefined,JSON.stringify(reply.exceptionDetails));
    return reply.result.value;
  };
  const $ = selector => `document.querySelector(${JSON.stringify(selector)})`;
  const until = async (expression,label) => {
    for (let n=0;n<140;n++) { if (await evalIn(expression)) return; await sleep(40); }
    assert.fail(`${label} · ${JSON.stringify(requests.slice(-5).map(r=>[r.method,r.url]))}`);
  };
  const shown = selector => `${$(selector)} !== null && ${$(selector)}.offsetHeight > 0`;
  const text = (selector,contains) => `${$(selector)}?.textContent.includes(${JSON.stringify(contains)})`;
  const go = pathname => c.send('Page.navigate',{url:origin+pathname});
  const click = selector => evalIn(`${$(selector)}.click()`);
  const set = (selector,value) => evalIn(`${$(selector)}.value=${JSON.stringify(value)}`);
  const file = (selector,name,data) => evalIn(`(() => {const dt=new DataTransfer(); dt.items.add(new File([${JSON.stringify(data)}],${JSON.stringify(name)}));const field=${$(selector)};field.files=dt.files;field.dispatchEvent(new Event('change'));})()`);
  const posts = () => requests.filter(r=>r.method==='POST');
  await go('/results/?date=2026-10-29');
  await until(shown('[data-module-view=location]'),'bundled rail discovery');
  assert.equal(await evalIn(`new Set(['activity-notes','sequential-records','location','recording'].map(key =>
    document.querySelector('[data-module-view='+key+'] svg').outerHTML)).size`),4);
  assert.ok(!assetRequests.some(path => path.startsWith('/results/module-assets/location_upload/') ||
    path.startsWith('/results/module-assets/recording_upload/')));
  assert.equal(await evalIn('document.querySelectorAll("footer a[href=\\"/recording-upload/\\"]").length'),1);
  await click('[data-module-view=report-example]');
  await until(text('#results-module-content','示例模块的专用主区')+' && '+text('#results-module-sidebar','示例模块的专用侧栏'),
    'a new module owns its panels without changes to the Results host');
  await click('[data-module-view=location]');
  await until(shown('#module-gps-form'),'GPS is hosted in the shared reader');
  assert.equal(posts().length,0);
  assert.equal(await evalIn(`${$('[data-module-view=location]')}.getAttribute('aria-current')`),'page');
  assert.equal(await evalIn(`${$('#reader')}.getAttribute('aria-label')`),'位置上传');
  await file('#module-gps-file','week.json',raw);
  await click('#module-gps-form button');
  await until(shown('#module-gps-preview'),'server preview visible');
  assert.equal(posts().length,1);
  assert.equal(posts()[0].url,gps+'/preview');
  assert.equal(posts()[0].body,raw);
  assert.equal(posts()[0].headers['x-location-upload-confirm'],undefined);
  assert.equal(await evalIn(`${$('#module-gps-submit')}.disabled`),true);
  await click('#module-gps-confirm');
  await file('#module-gps-file','replacement.json',raw);
  assert.equal(await evalIn(`${$('#module-gps-preview')}.hidden && !${$('#module-gps-confirm')}.checked`),true);
  await click('#module-gps-form button');
  await until(shown('#module-gps-preview'),'file must be previewed again');
  await click('#module-gps-confirm');
  await click('#module-gps-submit');
  await until(text('#module-detail','未知地点'),'GPS receipt/details');
  assert.equal(posts()[2].body,raw);
  assert.equal(posts()[2].headers['x-location-upload-confirm'],'true');
  assert.equal(await evalIn('location.search'),'?view=module&item=location&receipt='+batch);
  assert.ok(await evalIn(`${$('#module-receipts a')}.getAttribute('aria-current') === 'page'`));
  enabled = false;
  await c.send('Page.reload');
  await until(shown('#module-detail')+' && '+text('#module-detail','未知地点'),'reload reads existing detail despite disabled upload');
  assert.equal(posts().length,3);
  await click('#module-upload-view');
  await until(text('#module-status','当前不可上传'),'disabled uploads do not show forms');
  await evalIn('history.back()');
  await until(shown('#module-detail')+' && '+text('#module-detail',batch),'Back restores the receipt');
  enabled = true;
  await click('[data-module-view=recording]');
  await until(shown('#module-audio-form')+' && '+text('#module-status','当前仅收件'),'receive-only audio mode');
  await file('#module-audio-file','clip.wav','synthetic wav');
  await set('#module-audio-start','2025-01-02T03:04:00');
  await set('#module-audio-offset','+08:00');
  await click('#module-audio-form button');
  await until(text('#module-detail','当前仅收件'),'queued status is not a processing claim');
  assert.equal(posts()[3].headers['content-type'],'audio/wav');
  assert.equal(posts()[3].headers['x-recording-started-at'],'2025-01-02T03:04:00+08:00');
  assert.equal(posts()[3].body,'synthetic wav');
  assert.ok(!requests.some(r=>r.url.includes('/result?')));
  processing = true;
  await click('#module-refresh');
  await until(text('#module-list-status','处理服务已就绪')+' && '+text('#module-detail','等待处理'),'live worker with preserved receipt');
  audioBlocked = true;
  const blockedStart = requests.length;
  await click('#module-refresh');
  await until(text('#module-detail','不要重新上传')+' && '+text('#module-receipts','入库结果未知'),'blocked receipt is terminal even when worker is ready');
  assert.deepEqual(requests.slice(blockedStart).map(r=>[r.method,r.url]),[['GET',audio],['GET',audio+'/'+job]]);
  audioBlocked = false;
  enabled = false;
  await click('#module-refresh');
  await until(text('#module-list-status','处理已暂停')+' && '+text('#module-detail','处理已暂停'),'policy-off masks worker readiness');
  processing = false; enabled = true;
  exposedResult = 'unconfirmed';
  await click('#module-refresh');
  await until(text('#module-status','没有可确认的已发布结果'),'404 is not a successful result');
  exposedResult = true;
  await click('#module-refresh');
  await until(text('#module-detail','已确认入库的录音结果'),'display only confirmed results');
  await until(text('#module-detail summary','仅部分识别'),'failed windows are not silence');
  await click('#module-detail summary');
  await until(text('#module-detail details','03:04:06.500000Z'),'show missing UTC ranges');
  assert.ok(await evalIn(`${$('#module-detail')}.textContent.includes('<img') && !${$('#module-detail img')}`));
  await click('#module-detail button');
  await until(text('#module-detail','第二页'),'load the next transcript page');
  await c.send('Emulation.setEmulatedMedia',{features:[{name:'prefers-color-scheme',value:'dark'},{name:'prefers-reduced-motion',value:'reduce'}]});
  assert.equal(await evalIn(`getComputedStyle(${$('#module-refresh')}).colorScheme`),'dark');
  await c.send('Emulation.setDeviceMetricsOverride',{width:390,height:640,deviceScaleFactor:1,mobile:true});
  await click('[data-module-view=recording]');
  await until(`${$('#reader-pane')}.inert && ${$('#sidebar-toggle')}.getAttribute('aria-expanded') === 'true'`,'mobile sidebar can be pinned open');
  await click('#module-receipts a');
  await until(`!${$('#reader-pane')}.inert && document.activeElement.id === 'reader'`,'receipt selection returns focus to reader');
  assert.equal(await evalIn('document.documentElement.scrollWidth === innerWidth'),true);
  await go('/results/?view=module&item=https://network.invalid');
  await until(shown('#results-module-content')+' && '+text('#module-status','无法打开未知'),'unknown route is inert');
  assert.deepEqual(violations,[]);
  assert.equal(posts().length,4);
  authored = true;
  await go('/results/?view=module&item=location');
  await until(shown('#connect-form'),'manual bearer connection remains required');
  await set('#token',token);
  await click('#connect-form button');
  await until(shown('#module-gps-form'),'same memory-only bearer authenticates upload view');
  const withToken = requests.filter(r=>r.headers.authorization);
  assert.deepEqual(withToken.map(r=>[r.url,r.headers.authorization]),[[gps,'Bearer '+token]]);
  assert.equal(await evalIn('location.href.includes('+JSON.stringify(token)+') || localStorage.length !== 0 || sessionStorage.length !== 0'),false);
  authored = false; exposedResult = false; moduleCenter = false;
  const noCenterStart = requests.length;
  await go('/recording-upload/');
  await until(shown('#lookup-form')+' && '+text('#lane-status','当前仅收件'),'legacy standalone recording URL still opens');
  await set('#job-id',job); await click('#lookup-form button');
  await until(text('#status','当前仅收件'),'standalone owner lookup also respects receive-only mode');
  processing = true;
  await click('#refresh-lane');
  await until(text('#lane-status','处理服务已就绪')+' && '+text('#recent-recordings',job),'standalone refresh shows readiness and history');
  enabled = false;
  await click('#refresh-lane');
  await until(text('#lane-status','处理已暂停')+' && '+text('#recent-recordings',job)+' && '+`${$('#upload-fields')}.disabled`,'standalone pause preserves receipts and gates uploads');
  await go('/recording-upload/');
  await until(text('#lane-status','处理已暂停')+' && '+text('#recent-recordings',job),'legacy URL opens directly while disabled');
  exposedResult = 'unconfirmed';
  await click('#recent-recordings button');
  await until(text('#recording-result','没有可确认的已发布结果'),'standalone distinguishes an unconfirmed result');
  exposedResult = true;
  await click('#recent-recordings button');
  await until(text('#recording-result','已确认入库的录音结果'),'standalone uses the same confirmed result renderer');
  await click('#recording-result button');
  await until(text('#recording-result','第二页'),'standalone uses the same result pagination');
  assert.ok(!requests.slice(noCenterStart).some(r => r.url.startsWith('/v1/module-center')));

  enabled = true;
  await go('/results/');
  await until(shown('footer a[href="/recording-upload/"]'),'fallback remains available without the module center');
  assert.ok(await evalIn(`${$('footer a[href="/recording-upload/"]')}.getAttribute('href') === '/recording-upload/'`));
  moduleCenter = true; missingLocationAsset = true;
  const failureStart = requests.length;
  await go('/results/?date=2026-10-29');
  await until(shown('[data-module-view=recording]')+' && '+shown('.reading-date'),'missing optional GPS JS does not break activities or recording');
  assert.ok(await evalIn(shown('[data-module-view=location]')));
  assert.equal(await evalIn($('[data-module-view=other]')),null);
  await click('[data-module-view=recording]');
  await until(shown('#module-audio-form'),'recording is still mounted independently');
  await go('/results/?view=module&item=location');
  await until(text('#module-status','无法加载此内置页面'),'deep link to missing code fails closed');
  assert.ok(!requests.slice(failureStart).some(r => r.url.startsWith(gps)));
  assert.equal(posts().length,4);

  await go('/results/?view=module&item=recording');
  await until(shown('#module-audio-form'),'bundled recording form remains available');
  await file('#module-audio-file','clip.wav','synthetic wav');
  await set('#module-audio-start','2025-01-02T03:04:00');
  await set('#module-audio-offset','+08:00');
  for (const [code,message] of [[408,'接收录音超时'],[507,'录音暂存空间不足'],['trial-full','试用存储已到上限']]) {
    audioFailure = code;
    await click('#module-audio-form button');
    await until(text('#module-status',message),'bundled audio guard reports HTTP '+code);
    assert.equal(await evalIn('location.search'),'?view=module&item=recording');
  }
  // Exercise the browser deadline separately from the API's explicit HTTP 408.
  await evalIn(`(() => { const timeout = AbortSignal.timeout; AbortSignal.timeout = ms => timeout(ms === 2000000 ? 400 : ms); })()`);
  audioFailure = 'no-receipt';
  await click('#module-audio-form button');
  await until(text('#module-status','等待收件回执超时')+' && '+text('#module-status','不会自动重试'),'bundled client timeout leaves receipt uncertain');
  assert.equal(await evalIn('location.search'),'?view=module&item=recording');
  assert.deepEqual(posts().slice(4).map(r=>r.url),[audio,audio,audio,audio]);
  assert.deepEqual(violations,[]);
});

// Real Chromium and the packaged page, with a synthetic loopback HTTP API.
test('recording browser: requires capture time, uploads raw bytes, and displays job progress',
  {skip: process.env.EAR_WORKSPACE_BROWSER !== '1', timeout: 30000}, async t => {
  const token = 'W'.repeat(43);
  const job = '0199f0a0-0000-7aaa-9bbb-000000000001';
  const uploads = [], reads = [], probes = [], violations = [];
  const route = '/v1/recording-uploads';
  let noAuth = false, uploadFailure = 0, capabilityAvailable = true, jobState = 'blocked';
  const server = http.createServer(async (req, res) => {
    const send = (code, data, type = 'application/json') => {
      res.writeHead(code, {'Content-Type': type, ...HEADERS});
      res.end(data);
    };
    if (req.url === '/v1/session') {
      return send(200, JSON.stringify({test_no_auth: noAuth, recording_upload: true}));
    }
    if (req.url === route && req.method === 'POST') {
      const chunks = [];
      for await (const chunk of req) chunks.push(chunk);
      uploads.push({headers: req.headers, body: Buffer.concat(chunks).toString()});
      if (uploadFailure === 'no-receipt') return;
      if (uploadFailure === 'trial-full') return send(507, '{"code":"recording_trial_storage_full"}');
      if (uploadFailure) return send(uploadFailure, '{}');
      return send(202, JSON.stringify({id: job, duplicate: false, state: 'queued'}));
    }
    if (req.url === route && req.method === 'GET') {
      probes.push(req.headers.authorization);
      if (!capabilityAvailable) return send(404, '{}');
      return send(200, JSON.stringify({enabled: true, processing: true, items: []}));
    }
    if (req.url === route + '/' + job && req.method === 'GET') {
      reads.push(req.headers.authorization);
      return send(200, JSON.stringify({id: job, state: jobState, attempts: 1, error: jobState === 'blocked' ? 'commit_unknown' : null}));
    }
    const file = MODULE_ASSETS.get(req.url);
    if (!file) return send(404, '{}');
    const type = file.endsWith('.html') ? 'text/html' : file.endsWith('.js') ? 'text/javascript' : 'text/css';
    return send(200, fs.readFileSync(path.resolve(STATIC, file)), type + '; charset=utf-8');
  });
  // Isolate UI behavior from Chromium's connection-level retries of HTTP 408.
  server.maxRequestsPerSocket = 1;
  await new Promise(r => server.listen(0, '127.0.0.1', r));
  t.after(() => { server.close(); server.closeAllConnections(); });
  const origin = 'http://127.0.0.1:' + server.address().port;
  const cache = path.join(os.homedir(), '.cache/ms-playwright');
  const chrome = process.env.EAR_CHROME || path.join(cache, fs.readdirSync(cache).filter(n => n.startsWith('chromium_headless_shell')).sort().pop(), 'chrome-headless-shell-linux64/chrome-headless-shell');
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'ear-recording-browser-'));
  const proc = spawn(chrome, ['--no-sandbox', '--disable-gpu', '--disable-background-networking', '--disable-component-update', '--disable-sync', '--no-first-run', '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'], {stdio:['ignore','ignore','pipe']});
  const exited = new Promise(r => { proc.once('exit', r); proc.once('error', r); });
  t.after(async () => { proc.kill(); await exited; fs.rmSync(profile, {recursive:true,force:true}); });
  const debug = await new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(Error('Chromium startup timeout')), 10000);
    proc.once('error', e => { clearTimeout(timeout); reject(e); });
    proc.stderr.on('data', b => {
      const m = /DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/.exec(String(b));
      if (m) { clearTimeout(timeout); resolve(m[1]); }
    });
  });
  const targets = await (await fetch('http://127.0.0.1:' + debug + '/json')).json();
  const c = cdp(targets.find(x => x.type === 'page').webSocketDebuggerUrl);
  await c.ready;
  t.after(() => c.close());
  c.on(event => {
    if (event.method === 'Runtime.exceptionThrown') violations.push(event.params.exceptionDetails.text);
    if (event.method === 'Network.requestWillBeSent') {
      const url = event.params.request.url;
      if ((!url.startsWith(origin + '/') && !url.startsWith('data:')) || url.includes(token)) violations.push(url);
    }
  });
  for (const domain of ['Page', 'Runtime', 'Network']) await c.send(domain + '.enable');
  const run = async expression => {
    const r = await c.send('Runtime.evaluate', {expression, returnByValue: true});
    assert.equal(r.exceptionDetails, undefined, JSON.stringify(r.exceptionDetails));
    return r.result.value;
  };
  const until = async expression => {
    for (let i = 0; i < 150; i++) { if (await run(expression)) return; await sleep(35); }
    throw Error('Timed out: ' + expression);
  };
  await c.send('Page.navigate', {url: origin + '/recording-upload/'});
  await until('document.getElementById("connect-form")?.hidden === false');
  await run(`window.el = id => document.getElementById(id); el('token-input').value = '${token}'; el('connect-form').requestSubmit();`);
  assert.equal(await run("el('token-input').value"), '');
  await until("!el('upload-fields').disabled && el('lane-status').textContent.includes('处理服务已就绪')");
  assert.deepEqual(probes, ['Bearer ' + token]); // Initial owner list, not an upload retry.
  const pick = `const dt = new DataTransfer(); dt.items.add(new File(['RIFF0000WAVE'], 'sample.wav')); el('audio-file').files = dt.files;`;
  await run(`(() => { ${pick} el('upload-form').requestSubmit(); })()`);
  assert.deepEqual(uploads, []);
  await run("el('started-at').value = '2026-11-20T18:01:02'; el('upload-form').requestSubmit();");
  assert.deepEqual(uploads, []);
  await run("el('offset').value = '-07:00';");
  for (const [code, message] of [[408, '接收录音超时'], [507, '录音暂存空间不足'], ['trial-full', '试用存储已到上限']]) {
    uploadFailure = code;
    await run("el('upload-form').requestSubmit();");
    await until(`el('status').textContent.includes(${JSON.stringify(message)})`);
    assert.equal(await run("el('job-id').value"), '');
    assert.deepEqual(probes, ['Bearer ' + token]);
  }
  await run(`(() => { const timeout = AbortSignal.timeout; AbortSignal.timeout = ms => timeout(ms === 2000000 ? 400 : ms); })()`);
  uploadFailure = 'no-receipt';
  await run("el('upload-form').requestSubmit();");
  await until("el('status').textContent.includes('等待收件回执超时') && el('status').textContent.includes('不会自动重试')");
  assert.equal(await run("el('job-id').value"), '');
  assert.deepEqual(probes, ['Bearer ' + token]);
  uploadFailure = 0;
  await run("el('upload-form').requestSubmit();");
  await until(`el('job-id').value === '${job}' && el('status').textContent.includes('已接收，等待处理')`);
  assert.equal(uploads.length, 5);
  assert.deepEqual(probes, ['Bearer ' + token, 'Bearer ' + token]);
  const first = uploads.at(-1);
  assert.equal(first.body, 'RIFF0000WAVE');
  assert.equal(first.headers['content-type'], 'audio/wav');
  assert.equal(first.headers['x-recording-started-at'], '2026-11-20T18:01:02-07:00');
  assert.equal(first.headers.authorization, 'Bearer ' + token);
  assert.equal(first.headers.origin, origin);
  await until("el('status').textContent.includes('不要重新上传')");
  await sleep(3100); // The next scheduled poll would have fired by now if blocked were treated as active.
  assert.deepEqual(reads, ['Bearer ' + token]);
  assert.deepEqual(probes, ['Bearer ' + token, 'Bearer ' + token]);
  assert.equal(await run('sessionStorage.length + localStorage.length'), 0);
  noAuth = true;
  await c.send('Page.reload');
  await until('document.getElementById("recordings")?.hidden === false && !document.getElementById("lookup-fields").disabled');
  assert.equal(await run('document.getElementById("connect-form").hidden'), true);
  await run(`(() => { const el = id => document.getElementById(id); el('job-id').value = '${job}'; el('lookup-form').requestSubmit(); })()`);
  await until("document.getElementById('status').textContent.includes('入库结果未知')");
  assert.deepEqual(reads, ['Bearer ' + token, undefined]);
  assert.deepEqual(probes, ['Bearer ' + token, 'Bearer ' + token, undefined]);
  // A legacy backend with no owner list still supports manual receipt lookup.
  capabilityAvailable = false;
  jobState = 'queued';
  await run("document.getElementById('lookup-form').requestSubmit();");
  await until("document.getElementById('status').textContent.includes('处理状态尚未确认')");
  assert.deepEqual(reads, ['Bearer ' + token, undefined, undefined]);
  assert.deepEqual(probes, ['Bearer ' + token, 'Bearer ' + token, undefined, undefined]);
  assert.equal(uploads.length, 5);
  assert.deepEqual(violations, []);
});

test('preview settings browser: account view, module forms, CAS, idempotent jobs and isolated account switching',
  {skip:process.env.EAR_WORKSPACE_BROWSER!=='1', timeout:60000}, async t => {
  const tokenA = 'A'.repeat(43), tokenB = 'B'.repeat(43), tokenOff = 'C'.repeat(43);
  const base = '/v1/user-modules', common = `${base}/generic_preview`;
  const bJob = '0199f0a0-0000-7aaa-9bbb-000000000002';
  const injection = '<img src="https://never.invalid/pixel" onerror="window.executed=true">';
  const commonSummary = {module_id:'generic_preview',name:'Generic preview',description:injection,
    category:'application',version:null,has_settings:true,has_jobs:true};
  const other = {module_id:'b_only',name:'B only',description:'Empty task schema',category:'preprocessing',
    version:'1',has_settings:false,has_jobs:true};
  const settingsFields = {caption:{type:'string',label:'Caption',description:injection,min_length:1,max_length:24}};
  const jobFields = {
    count:{type:'integer',label:'Count',description:'Count',min:1,max:7},
    ratio:{type:'number',label:'Ratio',description:'Ratio',min:0,max:1},
    flag:{type:'boolean',label:'Flag',description:'Flag'}
  };
  const calls = [], unexpected = [], browserErrors = [], offOrigin = [];
  let aSettings = {revision:1,values:{caption:'A default'}}, aJob, done = false;
  const bSettings = {revision:1,values:{caption:'B default'}};
  const files = new Map([
    ['/results/','results.html'],['/results/results.js','results.js'],['/results/results.css','results.css'],
    ['/results/katex.min.js','katex.min.js'],['/results/results-settings.js','results-settings.js'],
    ['/results/module-center.js','module-center.js'],['/model-settings/model-settings.js','model-settings.js'],
    ['/workspace/workspace.js','workspace.js'],...MODULE_ASSETS
  ]);
  const reply = (res,code,value) => res.writeHead(code,{'Content-Type':'application/json',...HEADERS}).end(JSON.stringify(value));
  const server = http.createServer(async (req,res) => {
    const file = files.get(fixtureUrl(req).pathname);
    const auth = req.headers.authorization;
    if (file) {
      if (auth) unexpected.push('static bearer');
      const mime = file.endsWith('.css') ? 'text/css' : file.endsWith('.js') ? 'text/javascript' : 'text/html';
      return res.writeHead(200,{'Content-Type':mime+'; charset=utf-8',...HEADERS}).end(fs.readFileSync(path.join(STATIC,file)));
    }
    const account = auth === `Bearer ${tokenA}` ? 'A' : auth === `Bearer ${tokenB}` ? 'B' : auth === `Bearer ${tokenOff}` ? 'C' : null;
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = Buffer.concat(chunks).toString();
    const {method,url} = req;
    calls.push({account,method,url,body,contentType:req.headers['content-type']});
    if (req.headers.cookie || req.headers.referer || [tokenA,tokenB,tokenOff].some(token => url.includes(token) || body.includes(token))) unexpected.push(url);
    if (url === '/v1/session' && method === 'GET') return reply(res,200,account
      ? {test_no_auth:false,...(account === 'C' ? {} : {user_modules:true})} : {test_no_auth:false,multiuser_preview:true});
    if (url === '/v1/me' && method === 'GET' && account) return reply(res,200,{role:'user',subject:account});
    if (url === '/v1/settings/navigation' && method === 'GET' && !auth) return reply(res,200,{groups:[]});
    if (url === '/v1/web-views' && method === 'GET' && account) return reply(res,200,{modules:[]});
    const summaries = account === 'A' ? (aJob ? [aJob] : []) : [{request_id:bJob,state:'blocked'}];
    if ((account === 'A' || account === 'B')) {
      if (method === 'GET' && url === base) return reply(res,200,{items:account === 'A' ? [commonSummary] : [commonSummary,other]});
      if (method === 'GET' && url === common) return reply(res,200,{...commonSummary,settings_fields:settingsFields,
        settings:account === 'A' ? aSettings : bSettings,job_fields:jobFields,job_label:'Build preview',jobs:summaries});
      if (method === 'GET' && url === `${base}/b_only` && account === 'B') return reply(res,200,{...other,
        settings_fields:{},settings:null,job_fields:{},job_label:null,jobs:[]});
      if (method === 'PUT' && url === `${common}/settings` && account === 'A') {
        const change = JSON.parse(body);
        if (aSettings.revision === 1) {
          aSettings = {revision:2,values:{caption:'A server edit'}};
          return reply(res,409,{code:'revision_mismatch'});
        }
        aSettings = {revision:3,values:change.values}; return reply(res,200,aSettings);
      }
      if (method === 'POST' && url === `${common}/jobs` && account === 'A') {
        if (aJob) return reply(res,200,aJob);
        aJob = {request_id:JSON.parse(body).request_id,state:'queued'};
        return reply(res,503,{code:'store_unavailable'});
      }
      if (method === 'GET' && url === `${common}/jobs`) {
        if (account === 'A' && done) aJob.state = 'succeeded';
        return reply(res,200,{items:summaries});
      }
      if (method === 'GET' && url === `${common}/jobs/${account === 'A' ? aJob?.request_id : bJob}`) {
        return reply(res,200,{...summaries[0],...(account === 'A' && done ? {result:{preview:injection,account_text:'A result'}} : {})});
      }
      if (method === 'POST' && url === `${base}/b_only/jobs` && account === 'B') {
        return reply(res,200,{request_id:JSON.parse(body).request_id,state:'queued'});
      }
    }
    unexpected.push([account,method,url]); return reply(res,404,{code:'not_found'});
  });
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  t.after(() => { server.close(); server.closeAllConnections(); });
  const origin = `http://127.0.0.1:${server.address().port}`;
  const cache = path.join(os.homedir(),'.cache/ms-playwright');
  const chrome = process.env.EAR_CHROME || path.join(cache,fs.readdirSync(cache).filter(name => name.startsWith('chromium_headless_shell')).sort().pop(),
    'chrome-headless-shell-linux64/chrome-headless-shell');
  const profile = fs.mkdtempSync(path.join(os.tmpdir(),'ear-personal-browser-'));
  const proc = spawn(chrome,['--no-sandbox','--disable-gpu','--disable-background-networking','--disable-component-update',
    '--disable-sync','--remote-debugging-address=127.0.0.1','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],{stdio:['ignore','ignore','pipe']});
  t.after(async () => {
    if (proc.exitCode === null && proc.signalCode === null) await new Promise(resolve => { proc.once('close',resolve); proc.kill(); });
    fs.rmSync(profile,{recursive:true,force:true});
  });
  const debug = await new Promise((resolve,reject) => {
    const timeout = setTimeout(() => reject(Error('Chromium startup timeout')),10000);
    proc.once('error',error => { clearTimeout(timeout); reject(error); });
    proc.stderr.on('data',chunk => {
      const match = /DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/.exec(chunk);
      if (match) { clearTimeout(timeout); resolve(match[1]); }
    });
  });
  const tabs = await (await fetch('http://127.0.0.1:'+debug+'/json')).json();
  const c = cdp(tabs.find(tab => tab.type === 'page').webSocketDebuggerUrl); await c.ready;
  t.after(() => c.close());
  c.on(event => {
    if (event.method === 'Runtime.exceptionThrown' ||
        (event.method === 'Log.entryAdded' && /Content Security Policy|Refused to/.test(event.params.entry.text))) browserErrors.push(event.params);
    if (event.method === 'Network.requestWillBeSent' && !event.params.request.url.startsWith(origin+'/')) offOrigin.push(event.params.request.url);
  });
  for (const domain of ['Page','Runtime','Log','Network']) await c.send(domain+'.enable');
  const run = async code => {
    const {result,exceptionDetails} = await c.send('Runtime.evaluate',{expression:code,returnByValue:true,awaitPromise:true});
    assert.equal(exceptionDetails,undefined,JSON.stringify(exceptionDetails)); return result.value;
  };
  const until = async (code,label) => {
    for (let i=0;i<120;i++) { if (await run(code)) return; await sleep(25); }
    throw Error('Timed out: '+label);
  };
  await c.send('Page.navigate',{url:origin+'/results/'});
  await until('!document.getElementById("connect-form")?.hidden && !!document.getElementById("token")','anonymous login');
  await run(`window.byId = id => document.getElementById(id);
    window.enter = token => { byId('token').value = token; byId('connect-form').requestSubmit(); };
    window.choose = id => { byId('user-modules-select').value = id; byId('user-modules-select').dispatchEvent(new Event('change')); };
    window.field = (form,key) => byId('user-modules-'+form+'-form')?.querySelector('[data-field-key="'+key+'"]');`);
  assert.ok(await run(`!byId('multiuser-account') && !byId('personal-settings-nav') && byId('user-modules-panel').hidden`));
  assert.deepEqual(calls.map(call => call.url),['/v1/session']);
  await run(`enter(${JSON.stringify(tokenA)})`);
  await until(`!byId('board').hidden`,'A login');
  assert.ok(await run(`!byId('multiuser-account') && byId('account-settings-panel').hidden && byId('multiuser-subject').textContent === ''`));
  assert.ok(!calls.some(call => call.url.startsWith(base)));
  await run(`byId('settings-link').click();`);
  await until(`!byId('account-settings-panel').hidden && byId('multiuser-subject').textContent === 'A'`,'account in settings');
  assert.equal(await run(`byId('account-settings-link').getAttribute('aria-current')`),'page');
  assert.ok(await run(`!byId('personal-settings-nav').hidden && !byId('user-modules-setting-nav').hidden && byId('token').value === ''`));
  assert.equal(await run(`byId('user-modules-link').getAttribute('href')`),'/results/?view=settings&item=user-modules');
  assert.equal(await run(`byId('user-modules-link').textContent`),'模块设置与任务');
  // Old bookmarks resolve to the new settings page without a second login.
  await run(`history.pushState({},'', '/results/?view=user-modules'); dispatchEvent(new PopStateEvent('popstate'));`);
  await until(`!!byId('user-modules-select')?.querySelector('option[value="generic_preview"]')`,'A modules');
  assert.equal(await run(`location.search`),'?view=settings&item=user-modules');
  assert.ok(await run(`byId('account-settings-panel').hidden && byId('multiuser-subject').textContent === ''`));
  await run(`choose('generic_preview')`);
  await until(`field('settings','caption')?.value === 'A default'`,'A settings');
  assert.ok(await run(`!byId('user-modules-content').querySelector('img') && !window.executed`));
  assert.ok(await run(`byId('user-modules-content').textContent.includes(${JSON.stringify(injection)})`));

  await run(`field('settings','caption').value='A unsaved'; byId('user-modules-settings-form').requestSubmit();`);
  await until(`byId('user-modules-settings-form-submit').disabled && byId('user-modules-settings-status').textContent.includes('其他位置')`,'CAS conflict');
  assert.equal(await run(`field('settings','caption').value`),'A unsaved');
  await run(`byId('user-modules-reload-detail').click()`);
  await until(`field('settings','caption')?.value === 'A server edit'`,'CAS reload');
  await run(`field('settings','caption').value='A saved'; byId('user-modules-settings-form').requestSubmit();`);
  await until(`byId('user-modules-settings-revision').textContent === '修订 3'`,'CAS saved');
  assert.deepEqual(calls.filter(call => call.method === 'PUT').map(call => JSON.parse(call.body)),[
    {expected_revision:1,values:{caption:'A unsaved'}}, {expected_revision:2,values:{caption:'A saved'}}
  ]);

  await run(`field('job','count').value='8'; field('job','ratio').value='.25'; field('job','flag').value='false';
    byId('user-modules-job-form').requestSubmit();`);
  assert.ok(await run(`byId('user-modules-job-submit-status').textContent.includes('Count')`));
  assert.equal(calls.filter(call => call.method === 'POST').length,0);
  await run(`field('job','count').value='3'; byId('user-modules-job-form').requestSubmit();`);
  await until(`!byId('user-modules-job-retry').hidden && !byId('user-modules-job-retry').disabled`,'unconfirmed task');
  await run(`byId('user-modules-job-retry').click();`);
  await until(`byId('user-modules-job-status').textContent.includes('已排队')`,'retry receipt');
  const posts = calls.filter(call => call.method === 'POST');
  assert.equal(posts.length,2); assert.equal(posts[0].body,posts[1].body);
  const {request_id,payload} = JSON.parse(posts[0].body);
  assert.match(request_id,/^[a-f0-9-]{14}4[a-f0-9-]{21}$/);
  assert.deepEqual(payload,{count:3,ratio:.25,flag:false});
  done = true;
  await run(`byId('user-modules-jobs-refresh').click();`);
  await until(`!byId('user-modules-job-result').hidden && byId('user-modules-job-result').textContent.includes('A result')`,'A result');
  assert.equal(await run(`byId('user-modules-job-result').childElementCount`),0);
  assert.deepEqual(JSON.parse(await run(`byId('user-modules-job-result').textContent`)),{preview:injection,account_text:'A result'});

  // A response with headers already accepted can finish parsing after switching accounts.
  await run(`window.oldSettings = field('settings','caption'); oldSettings.value='A pending';
    window.oldTask = field('job','ratio'); oldTask.value='0.9'; window.oldResult = byId('user-modules-job-result');
    const original = window.fetch;
    window.fetch = (url,options) => {
      if (options?.method !== 'PUT') return original(url,options);
      window.oldSignal = options.signal;
      return Promise.resolve({ok:true,status:200,json:() => new Promise(resolve => { window.deliver = resolve; })});
    };
    byId('user-modules-settings-form').requestSubmit();`);
  await until(`typeof deliver === 'function'`,'held A settings response');
  await run(`byId('account-settings-link').click();`);
  await until(`!byId('account-settings-panel').hidden && byId('multiuser-subject').textContent === 'A'`,'A before switch');
  assert.ok(await run(`oldSignal.aborted && oldSettings.value === '' && oldTask.value === '' && oldResult.textContent === '' &&
    byId('user-modules-content').childElementCount === 0 && byId('user-modules-panel').hidden`));
  await run(`byId('multiuser-switch').click();`);
  assert.ok(await run(`!byId('personal-settings-nav') && byId('account-settings-panel').hidden &&
    byId('multiuser-subject').textContent === '' && location.search === ''`));
  await run(`enter(${JSON.stringify(tokenB)})`);
  await until(`!byId('board').hidden`,'B login');
  await run(`byId('settings-link').click();`);
  await until(`byId('multiuser-subject').textContent === 'B'`,'B in account settings');
  await run(`byId('user-modules-link').click()`);
  await until(`!!byId('user-modules-select')?.querySelector('option[value="b_only"]')`,'B modules');
  await run(`choose('generic_preview')`);
  await until(`field('settings','caption')?.value === 'B default'`,'B settings');
  await run(`deliver({revision:55,values:{caption:'A stale'}});`);
  assert.ok(await run(`field('settings','caption').value === 'B default' && !byId('user-modules-content').textContent.includes('A result') &&
    byId('user-modules-settings-revision').textContent === '修订 1' && field('job','ratio').value === ''`));
  await run(`document.querySelector('[data-request-id="${bJob}"]').click()`);
  await until(`byId('user-modules-job-status').textContent.includes('已阻塞')`,'B job');
  assert.ok(await run(`byId('user-modules-job-result').hidden && byId('user-modules-job-result').textContent === ''`));
  await run(`choose('b_only')`);
  await until(`!!byId('user-modules-job-form-submit')`,'empty schema');
  assert.ok(await run(`!byId('user-modules-settings-form')`));
  await run(`byId('user-modules-job-form').requestSubmit();`);
  await until(`byId('user-modules-job-status').textContent.includes('已排队')`,'empty task receipt');
  assert.deepEqual(JSON.parse(calls.find(call => call.method === 'POST' && call.account === 'B').body).payload,{});
  await run(`byId('account-settings-link').click(); byId('multiuser-switch').click(); enter(${JSON.stringify(tokenOff)});`);
  await until(`!byId('board').hidden`,'feature disabled account login');
  await run(`byId('settings-link').click();`);
  await until(`byId('multiuser-subject').textContent === 'C'`,'feature disabled account settings');
  assert.ok(await run(`byId('user-modules-setting-nav').hidden && byId('user-modules-content').childElementCount === 0 &&
    !byId('account-settings-panel').hidden && sessionStorage.length === 0 && localStorage.length === 0 && document.cookie === ''`));
  for (const call of calls.filter(({url}) => url.startsWith(base))) {
    assert.ok(['A','B'].includes(call.account)); assert.doesNotMatch(call.url,/[?#]/);
    if (call.method === 'GET') assert.equal(call.body,'');
    else assert.equal(call.contentType,'application/json');
  }
  assert.deepEqual(unexpected,[]); assert.deepEqual(browserErrors,[]); assert.deepEqual(offOrigin,[]);
});

test('formal multiuser browser: verified login, lane-specific settings, and a clean workspace after switching',
  {skip:process.env.EAR_WORKSPACE_BROWSER!=='1', timeout:60000}, async t => {
  const tokens = {A:'A'.repeat(43), B:'B'.repeat(43), operator:'T'.repeat(43), wrongMode:'X'.repeat(43)};
  const coreItems = [{id:'model-gateway',label:'大模型调用'}, {id:'collection-modules',label:'采集渠道管理'},
    {id:'preprocessing-modules',label:'预处理模块管理'}, {id:'application-modules',label:'应用管理'}];
  const seq = appViews.find(view => view.id === 'sequential_records');
  const rawDir = path.join(applications,'../client_support/raw_materials/web');
  const rawApp = {id:'raw_materials',category:'client_support',frontend:require(path.join(rawDir,'manifest.json')).frontend};
  const rawCalls = [];
  const receipt = {id:'synthetic-receipt-'+ 'a'.repeat(80), kind:'recording_audio', media_type:'audio/mp4',
    captured_at:'2026-01-01T00:00:00Z', ended_at:'2026-01-01T00:01:00Z', size:12345, state:'accepted',
    payload:'private synthetic payload'};
  const context = {...receipt, id:'synthetic-context', kind:'recording_context',media_type:'application/gzip',
    captured_at:'2026-02-01T00:00:00Z',ended_at:null,state:'dispatched'};
  let rawStatus = 200, rawEmpty = false;
  const recording = {id:'recording_upload',frontend:require(path.join(recordingWeb,'manifest.json')).frontend};
  const calls = [], unexpected = [], browserErrors = [];
  const files = new Map([
    ['/results/','results.html'],['/results/results.js','results.js'],['/results/results.css','results.css'],
    ['/results/katex.min.js','katex.min.js'],['/results/results-settings.js','results-settings.js'],
    ['/results/module-center.js','module-center.js'],['/model-settings/model-settings.js','model-settings.js'],
    ['/workspace/workspace.js','workspace.js'],...MODULE_ASSETS,
    ...rawApp.frontend.assets.map(name => ['/results/module-assets/raw_materials/'+name,path.join(rawDir,name)])
  ]);
  const reply = (res,code,value) => res.writeHead(code,{'Content-Type':'application/json',...HEADERS}).end(JSON.stringify(value));
  const server = http.createServer((req,res) => {
    const {pathname,searchParams} = fixtureUrl(req);
    const {authorization,cookie,referer} = req.headers;
    const file = files.get(pathname);
    if (file) {
      if (authorization) unexpected.push('static bearer');
      const mime = file.endsWith('.css') ? 'text/css' : file.endsWith('.js') ? 'text/javascript' : 'text/html';
      return res.writeHead(200,{'Content-Type':mime+'; charset=utf-8',...HEADERS}).end(fs.readFileSync(path.resolve(STATIC,file)));
    }
    const account = Object.keys(tokens).find(key => authorization === 'Bearer '+tokens[key]) ?? null;
    const ordinary = account === 'A' || account === 'B';
    const operator = account === 'operator';
    calls.push([account,pathname]);
    if (req.method !== 'GET' || cookie || referer || (authorization && !account) ||
        Object.values(tokens).some(token => req.url.includes(token))) unexpected.push([account,pathname]);
    if (pathname === '/v1/session') return reply(res,200, account === 'wrongMode'
      ? {test_no_auth:false,multiuser_preview:true}
      : {test_no_auth:false,multiuser:true,...(account === 'A' ? {chat_evidence_read:true,recording_upload:true,module_center:true} : {})});
    if (pathname === '/v1/me' && account) return reply(res,200,{role:operator?'admin':'user',subject:account});
    if (pathname === '/v1/settings/navigation' && ordinary && !searchParams.size) {
      return reply(res,200,{groups:account==='A' ? [{id:'core',label:'核心',items:coreItems}] : []});
    }
    if (pathname === '/v1/web-views' && ordinary && !searchParams.size) {
      return reply(res,200,{modules:[{...seq,frontend:{...seq.frontend,home:true}},...(account==='A' ? [recording,rawApp] : [])]});
    }
    if (pathname === '/v1/raw-materials' && account === 'A' && ['/v1/raw-materials','/v1/raw-materials?before=12'].includes(req.url)) {
      rawCalls.push(req.url);
      if (rawStatus !== 200) return reply(res,rawStatus,{message:'private synthetic error'});
      if (rawEmpty) return reply(res,200,{items:[],next_before:null});
      return reply(res,200,searchParams.size ? {items:[context],next_before:null} : {items:[receipt],next_before:12});
    }
    if (pathname === '/v1/source-timeline' && ordinary) {
      const start = new Date(Date.parse(searchParams.get('start')) + 3600000).toISOString();
      const items = account==='A' && searchParams.get('kind')==='audio_ref'
        ? [{id:mock.id('audio',1),kind:'audio_ref',source:'legacy-ear',start,end:start,
          text:'仅账号 A 可见的录音',title:'A lane',role:null,truncated:false}] : [];
      return reply(res,200,{items,next_cursor:null});
    }
    if (pathname === '/v1/week-coverage' && ordinary) {
      const days = searchParams.get('days').split(',').map(pair => {
        const [start,end] = pair.split('/').map(Date.parse);
        return '0'.repeat(Math.ceil((end-start)/300000));
      });
      return reply(res,200,{slot_seconds:300,timeline:{state:'ready',days},activity:{state:'ready',days}});
    }
    if (pathname === '/v1/settings/model' && operator) return reply(res,200,{model:'operator-model',revision:1});
    if (pathname === '/v1/module-center' && operator) return reply(res,200,{modules:[{
      id:'fixture_import',category:'collection',name:'Operator-only connector',description:'Operator lane connector',
      frontend:null,enabled:true,revision:1,state:'manual',pending:false
    }]});
    unexpected.push([account,pathname]); return reply(res,403,{code:'forbidden'});
  });
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  t.after(() => { server.close(); server.closeAllConnections(); });
  const origin = `http://127.0.0.1:${server.address().port}`;
  const cache = path.join(os.homedir(),'.cache/ms-playwright');
  const chrome = process.env.EAR_CHROME || path.join(cache,fs.readdirSync(cache).filter(name => name.startsWith('chromium_headless_shell')).sort().pop(),
    'chrome-headless-shell-linux64/chrome-headless-shell');
  const profile = fs.mkdtempSync(path.join(os.tmpdir(),'ear-formal-browser-'));
  const proc = spawn(chrome,['--no-sandbox','--disable-gpu','--disable-background-networking','--disable-component-update',
    '--disable-sync','--remote-debugging-address=127.0.0.1','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],{stdio:['ignore','ignore','pipe']});
  t.after(async () => {
    if (proc.exitCode === null && proc.signalCode === null) await new Promise(resolve => { proc.once('close',resolve); proc.kill(); });
    fs.rmSync(profile,{recursive:true,force:true});
  });
  const debug = await new Promise((resolve,reject) => {
    const timeout = setTimeout(() => reject(Error('Chromium startup timeout')),10000);
    proc.once('error',error => { clearTimeout(timeout); reject(error); });
    proc.stderr.on('data',chunk => {
      const match = /DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/.exec(chunk);
      if (match) { clearTimeout(timeout); resolve(match[1]); }
    });
  });
  const tabs = await (await fetch('http://127.0.0.1:'+debug+'/json')).json();
  const c = cdp(tabs.find(tab => tab.type === 'page').webSocketDebuggerUrl); await c.ready;
  t.after(() => c.close());
  c.on(event => {
    if (event.method === 'Runtime.exceptionThrown' ||
        (event.method === 'Log.entryAdded' && /Content Security Policy|Refused to/.test(event.params.entry.text))) browserErrors.push(event.params);
    if (event.method === 'Network.requestWillBeSent' && !event.params.request.url.startsWith(origin+'/')) browserErrors.push(event.params.request.url);
  });
  for (const domain of ['Page','Runtime','Log','Network']) await c.send(domain+'.enable');
  const run = async expression => {
    const {result,exceptionDetails} = await c.send('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});
    assert.equal(exceptionDetails,undefined,JSON.stringify(exceptionDetails)); return result.value;
  };
  const until = async (expression,label) => {
    for (let i=0;i<120;i++) { if (await run(expression)) return; await sleep(25); }
    assert.fail(label);
  };
  await c.send('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true});
  await c.send('Page.navigate',{url:origin+'/results/?date=2026-10-29'});
  await until('document.querySelector("#account-settings-panel:not([hidden]) #connect-form:not([hidden])")?.checkVisibility()', 'formal login in Settings → Account');
  assert.ok(await run(`!document.getElementById('reader-pane').inert && document.documentElement.scrollWidth === innerWidth`));
  await c.send('Emulation.clearDeviceMetricsOverride');
  await run(`window.byId = id => document.getElementById(id);
    window.boardAtLogin = byId('board');
    window.enter = token => { byId('token').value = token; byId('connect-form').requestSubmit(); };
    window.openAccount = () => { byId('settings-link').click(); byId('account-settings-link').click(); };
    window.loginFormVisible = () => byId('account-settings-panel').contains(byId('connect-form')) && byId('connect-form').checkVisibility();
    window.switchAccount = () => { openAccount(); byId('multiuser-switch').click(); };
    window.seqSource = () => byId('sequential-records-source');
    window.demoWording = () => /多用户预览|合成数据|预览账号/.test(document.body.innerText);
    window.holds = {};
    // Gate a buffered real HTTP response at body delivery, where Chromium's fetch abort alone is insufficient.
    const fetchReal = window.fetch.bind(window);
    window.holdNext = (key, match) => { holds[key] = {match}; };
    window.fetch = async (url, options) => {
      const hold = Object.values(holds).find(h => !h.signal && h.match(url));
      if (hold) hold.signal = options.signal;
      const response = await fetchReal(url,options);
      if (!hold) return response;
      const body = await response.json();
      return {ok:response.ok,status:response.status,json:() => new Promise(resolve => { hold.release = () => resolve(body); })};
    };`);
  assert.deepEqual(calls,[[null,'/v1/session']]);
  assert.ok(await run(`!demoWording() && !byId('multiuser-account') && !byId('board').querySelector('.icon-rail #multiuser-switch')`));
  await run(`enter(${JSON.stringify(tokens.operator)})`);
  await until(`byId('connection-status').textContent.includes('普通账号') && !byId('connection-status').textContent.includes('请输入普通账号的 API')`, 'administrator token is rejected as a workspace login');
  assert.deepEqual(calls.slice(1),[['operator','/v1/me']]);
  await run(`enter(${JSON.stringify(tokens.wrongMode)})`);
  await until(`byId('connection-status').textContent.includes('暂时无法连接账号')`, 'rejects authenticated response without multiuser:true');
  assert.deepEqual(calls.slice(2),[['wrongMode','/v1/me'],['wrongMode','/v1/session']]);
  await run(`enter(${JSON.stringify(tokens.A)})`);
  await until(`document.querySelector('.event-list')?.textContent.includes('仅账号 A 可见的录音')`, 'A workspace loads after ordinary role validation');
  assert.deepEqual(calls.slice(4,7),[['A','/v1/me'],['A','/v1/session'],['A','/v1/web-views']]);
  assert.ok(await run(`location.search === '?date=2026-10-29' && seqSource().value === 'all' && !seqSource().options[2].disabled &&
    !!document.querySelector('[data-module-view="recording"]') && !demoWording()`));

  await run(`holdNext('stream', url => url.startsWith('/v1/source-timeline?') && url.includes('source=legacy-ear') && url.includes('kind=audio_ref'));
    seqSource().value = 'legacy-ear'; seqSource().dispatchEvent(new Event('change'));
    holdNext('navigation', url => url === '/v1/settings/navigation');`);
  await until(`typeof holds.stream.release === 'function'`, 'A view data buffered');
  await run(`openAccount()`);
  await until(`typeof holds.navigation.release === 'function' && byId('multiuser-subject').textContent === 'A'`, 'A navigation buffered in Settings → Account');
  await run(`switchAccount()`);
  assert.ok(await run(`loginFormVisible() && holds.navigation.signal.aborted && holds.stream.signal.aborted && byId('multiuser-subject').textContent === '' && !demoWording()`));
  await run(`enter(${JSON.stringify(tokens.B)})`);
  await until(`document.querySelector('.daily-state')?.textContent.includes('当天没有符合条件的事件')`, 'B sees its empty workspace');
  assert.ok(await run(`location.search === '' && seqSource().value === 'all' && seqSource().options[2].disabled &&
    !document.querySelector('[data-module-view="recording"]') && !document.body.textContent.includes('仅账号 A 可见的录音')`));
  await run(`openAccount()`);
  await until(`byId('multiuser-subject').textContent === 'B' && byId('results-settings-nav-status').hidden`, 'B has its own settings directory');
  await run(`holds.stream.release(); holds.navigation.release();`);
  // Test what B can actually open, not the count of hidden links in the personal menu.
  assert.deepEqual(await run(`Array.from(byId('results-settings-nav').querySelectorAll('a')).filter(a => a.checkVisibility()).map(a => a.id)`), ['account-settings-link']);
  assert.ok(await run(`byId('user-modules-setting-nav').hidden && !byId('my-devices-link').checkVisibility() &&
    !byId('results-collection-modules') && byId('results-model-setting-model-gateway').hidden && !demoWording()`));
  assert.deepEqual(calls.filter(([,url]) => url === '/v1/settings/navigation'),[['A','/v1/settings/navigation'],['B','/v1/settings/navigation']]);

  await run(`switchAccount(); enter(${JSON.stringify(tokens.A)});`);
  await until(`document.querySelector('.event-list')?.textContent.includes('仅账号 A 可见的录音')`, 'A can log in again');
  const setting = id => `document.querySelector('#results-settings-nav a[href$="item=${id}"]')`;
  await run(`openAccount()`);
  await until(`!!${setting('model-gateway')} && !!${setting('collection-modules')}`, 'only A sees configured operator navigation');
  await run(`${setting('model-gateway')}.click()`);
  assert.ok(await run(`byId('results-model-connect-form').checkVisibility() && byId('results-model-saved-model').textContent !== 'operator-model'`));
  await run(`byId('results-model-token-input').value = ${JSON.stringify(tokens.operator)}; byId('results-model-connect-form').requestSubmit();`);
  await until(`byId('results-model-saved-model').textContent === 'operator-model'`, 'model reads using the separately entered admin bearer');
  await run(`${setting('collection-modules')}.click()`);
  const broker = what => `document.querySelector('#results-collection-modules [data-module-center="${what}"]')`;
  assert.ok(await run(`${broker('connect')}.checkVisibility() && byId('results-model-saved-model').textContent !== 'operator-model'`));
  await run(`${broker('token')}.value = ${JSON.stringify(tokens.operator)}; ${broker('connect')}.requestSubmit();`);
  await until(`${broker('modules')}.textContent.includes('Operator-only connector')`, 'broker reads using the separately entered admin bearer');
  await run(`holdNext('broker', url => url === '/v1/module-center'); ${broker('refresh')}.click();`);
  await until(`typeof holds.broker.release === 'function'`, 'administrator broker response buffered');
  await run(`switchAccount(); enter(${JSON.stringify(tokens.B)})`);
  await until(`document.querySelector('.daily-state')?.textContent.includes('当天没有符合条件的事件')`, 'B returns without A operator settings');
  await run(`openAccount(); holds.broker.release();`);
  await until(`byId('multiuser-subject').textContent === 'B' && byId('results-settings-nav-status').hidden`, 'B navigation remains neutral after late admin result');
  assert.ok(await run(`holds.broker.signal.aborted && !${setting('model-gateway')} && !byId('results-collection-modules') &&
    !document.body.textContent.includes('Operator-only connector') && byId('token').value === '' &&
    boardAtLogin === byId('board') && !demoWording() && sessionStorage.length === 0 && localStorage.length === 0 && document.cookie === ''`));
  await run(`switchAccount(); enter(${JSON.stringify(tokens.A)})`);
  await until(`!!document.querySelector('.sequential-feed')`, 'A workspace reinitialized');
  await run(`openAccount()`);
  await until(`!!${setting('collection-modules')}`, 'fresh settings for returning A');
  assert.ok(await run(`${setting('collection-modules')}.click(); ${broker('connect')}.checkVisibility() && !${broker('modules')}.children.length && !${broker('token')}.value`));
  assert.ok(await run(`${setting('model-gateway')}.click(); byId('results-model-connect-form').checkVisibility() && !byId('results-model-token-input').value && byId('results-model-saved-model').textContent === '—'`));
  assert.deepEqual(calls.filter(([,url]) => ['/v1/settings/model','/v1/module-center'].includes(url)),
    [['operator','/v1/settings/model'],['operator','/v1/module-center'],['operator','/v1/module-center']]);
  await t.test('raw materials application: private receipt order, pagination, mobile refresh and cleanup', async () => {
    assert.deepEqual(rawCalls,[]);
    const tab = `document.querySelector('[data-module-view="raw-materials"]')`;
    assert.ok(await run(`${tab}.checkVisibility() && ${tab}.getAttribute('aria-label')==='收件记录'`));
    await c.send('Emulation.setDeviceMetricsOverride',{width:320,height:740,deviceScaleFactor:1,mobile:true});
    await run(`${tab}.click()`);
    await until(`document.querySelector('.raw-materials li')?.textContent.includes('synthetic-receipt')`, 'A received metadata');
    assert.ok(await run(`location.search === '?view=module&item=raw-materials' &&
      byId('results-module-heading').textContent === '收件记录' && !byId('reader-pane').inert &&
      document.querySelector('.raw-materials li').textContent.includes('非转写结果') &&
      !document.body.textContent.includes('private synthetic payload') &&
      byId('reader').scrollWidth === byId('reader').clientWidth && document.documentElement.scrollWidth === innerWidth`));
    rawStatus = 503;
    await run(`byId('raw-materials-older').click()`);
    await until(`document.querySelector('.raw-materials [role=status]').textContent.includes('读取失败')`, 'older page error can be retried');
    assert.ok(await run(`document.querySelectorAll('.raw-materials li').length === 1 && !document.body.textContent.includes('private synthetic error')`));
    rawStatus = 200;
    await run(`byId('raw-materials-older').click()`);
    await until(`document.querySelector('.raw-materials li:nth-child(2)')?.textContent.includes('已归档')`, 'later capture received earlier is appended without resorting');
    assert.ok(await run(`document.querySelector('.raw-materials li:first-child').textContent.includes('synthetic-receipt') &&
      byId('raw-materials-older').hidden && !document.querySelector('.raw-materials a, .raw-materials audio')`));
    assert.deepEqual(rawCalls,['/v1/raw-materials','/v1/raw-materials?before=12','/v1/raw-materials?before=12']);
    rawEmpty = true;
    await run(`byId('raw-materials-refresh').click()`);
    await until(`document.querySelector('.raw-materials [role=status]').textContent.includes('尚未收到')`, 'empty list after refresh');
    assert.ok(await run(`!document.querySelector('.raw-materials li') && byId('raw-materials-older').hidden`));
    rawEmpty = false;
    await run(`byId('raw-materials-refresh').click()`);
    await until(`!!document.querySelector('.raw-materials li')`, 'list restored after refresh');
    rawStatus = 403;
    await run(`byId('raw-materials-older').click()`);
    await until(`document.querySelector('.raw-materials [role=status]').textContent.includes('无权')`, 'withdrawn read permission');
    assert.ok(await run(`!document.querySelector('.raw-materials li') && byId('raw-materials-older').hidden`));
    rawStatus = 200;
    await run(`byId('raw-materials-refresh').click()`);
    await until(`!!document.querySelector('.raw-materials li')`, 'page one before switch');
    await run(`holdNext('materials', url => url === '/v1/raw-materials?before=12'); byId('raw-materials-older').click()`);
    await until(`typeof holds.materials.release === 'function'`, 'late response buffered');
    await c.send('Emulation.clearDeviceMetricsOverride');
    await run(`switchAccount(); enter(${JSON.stringify(tokens.B)})`);
    await until(`!!document.querySelector('.sequential-feed')`, 'B signed in');
    await run(`holds.materials.release()`);
    assert.ok(await run(`holds.materials.signal.aborted && !${tab} && !document.querySelector('.raw-materials') &&
      !document.body.textContent.includes('synthetic-receipt') && !document.body.textContent.includes('synthetic-context') &&
      !sessionStorage.length && !localStorage.length && !document.cookie`));
  });
  assert.deepEqual(unexpected,[]); assert.deepEqual(browserErrors,[]);
});

test('production settings browser: scoped parameters, confirmed key clearing, and cleanup on account switch',
  {skip:process.env.EAR_WORKSPACE_BROWSER!=='1', timeout:60000}, async t => {
  const token = {A:'a'.repeat(43), B:'b'.repeat(43), admin:'c'.repeat(43)};
  const base = 'https://first.example/v1', other = 'https://second.example:8443/v1';
  const controls = '/v1/settings/module-controls', modelPath = '/v1/settings/account-model';
  const recording = {id:'recording_upload',category:'preprocessing',name:'录音示例',description:'合成录音模块',version:null,frontend:null};
  const view = {id:'activity_notes',category:'application',name:'应用示例',description:'合成应用',version:null,frontend:null};
  const {settings} = require(path.join(recordingWeb,'manifest.json'));
  const adminFields = Object.fromEntries(Object.entries(settings.fields)
    .filter(([, field]) => field.scope === 'system').map(([key, {scope, ...field}]) => [key, field]));
  const spec = (type,label,value,bounds = {}) => ({type,label,description:'Synthetic setting',default:value,apply:'live',...bounds});
  const accountFields = {flag:spec('boolean','Flag',false), count:spec('integer','Count',2,{min:1,max:4}),
    ratio:spec('number','Ratio',0.25,{min:0,max:1}), note:spec('string','Note','first',{min_length:1,max_length:6})};
  const fieldsFor = who => who === 'admin' ? adminFields : accountFields;
  const defaults = who => Object.fromEntries(Object.entries(fieldsFor(who)).map(([key,field]) => [key,field.default]));
  const lane = {A:{enabled:false,revision:1}, B:{enabled:false,revision:1}, admin:{enabled:true,revision:1}};
  const values = {A:defaults('A'), B:{...defaults('B'),note:'B only'}, admin:defaults('admin')};
  let dropClearResponse = false, dropModuleResponse = false;
  let allowPublic = false, approved = [base,other], saved = {revision:1,base_url:null,model:null,has_api_key:false};
  const calls = [], unexpected = [], browserErrors = [];
  let origin;
  const navItems = [
    {id:'collection-modules',label:'采集渠道管理'}, {id:'preprocessing-modules',label:'预处理模块管理'},
    {id:'application-modules',label:'应用管理'}
  ];
  const assets = new Map([
    ['/results/','results.html'], ['/results/results.js','results.js'], ['/results/results.css','results.css'],
    ['/results/katex.min.js','katex.min.js'], ['/results/results-settings.js','results-settings.js'],
    ['/results/module-center.js','module-center.js'], ['/model-settings/model-settings.js','model-settings.js'],
    ['/workspace/workspace.js','workspace.js'], ...MODULE_ASSETS
  ]);
  function projectModel() {
    const {has_api_key,revision,base_url,model} = saved, configured = approved.includes(base_url) || (allowPublic && base_url !== null);
    return {configured,has_api_key,revision,base_url:configured?base_url:null,model:configured?model:null,approved_base_urls:approved,...(allowPublic ? {allow_public_https:true} : {})};
  }
  const server = http.createServer(async (req,res) => {
    const loseResponse = () => res.writeHead(200,{'Content-Type':'application/json','Content-Length':'99',Connection:'close',...HEADERS}).end('{');
    const reply = (status,value) => res.writeHead(status,{'Content-Type':'application/json',...HEADERS}).end(JSON.stringify(value));
    const {pathname,search} = fixtureUrl(req);
    const {authorization,cookie,referer} = req.headers;
    if (assets.has(pathname)) {
      if (authorization) unexpected.push('static bearer');
      const file = assets.get(pathname);
      const mime = file.endsWith('.css') ? 'text/css' : file.endsWith('.js') ? 'text/javascript' : 'text/html';
      return res.writeHead(200,{'Content-Type':mime,...HEADERS}).end(fs.readFileSync(path.resolve(STATIC,file)));
    }
    const who = Object.keys(token).find(id => authorization === 'Bearer ' + token[id]);
    const method = req.method;
    let body;
    if (method === 'PUT') {
      let raw = '';
      for await (const chunk of req) raw += chunk;
      body = JSON.parse(raw);
      if (req.headers.origin !== origin || req.headers['content-type'] !== 'application/json') unexpected.push('write boundary');
    }
    calls.push({who,method,pathname,body});
    if (cookie || referer || (authorization && !who) || body?.subject || body?.account) unexpected.push('request boundary');
    if (method === 'GET' && pathname === '/v1/session') return reply(200,{test_no_auth:false,multiuser:true,
      ...(who ? {account_module_controls:true} : {}), ...(who === 'A' ? {account_model_settings:true} : {})});
    if (method === 'GET' && pathname === '/v1/me' && who) return reply(200,{role:who==='admin'?'admin':'user',subject:who});
    if (method === 'GET' && pathname === '/v1/settings/navigation' && lane[who] && who !== 'admin') {
      return reply(200,{groups:[{id:'core',label:'核心',items:who==='A'?[...navItems,{id:'model-gateway',label:'大模型调用'}]:navItems}]});
    }
    if (method === 'GET' && pathname === '/v1/web-views' && lane[who] && who !== 'admin') return reply(200,{modules:[]});
    if (who === 'A' && pathname === modelPath && !search) {
      if (method === 'GET') return reply(200,projectModel());
      if (method === 'PUT') {
        if (body.expected_revision !== saved.revision) return reply(409,{code:'account_model_conflict'});
        if (body.clear === true) {
          if (Object.keys(body).sort().join(',') !== 'clear,expected_revision') unexpected.push('invalid clear body');
          saved = {revision:saved.revision + 1,base_url:null,model:null,has_api_key:false};
          if (dropClearResponse) { dropClearResponse = false; return loseResponse(); }
          return reply(200,projectModel());
        }
        if (!allowPublic && !approved.includes(body.base_url)) return reply(422,{code:'account_model_base_not_approved'});
        if (body.model === 'fixture-rejected') return reply(422,{code:'invalid_input',detail:body.api_key});
        if ((saved.base_url !== body.base_url || !saved.has_api_key) && !body.api_key) return reply(422,{code:'account_model_key_required'});
        saved = {revision:saved.revision + 1,base_url:body.base_url,model:body.model,has_api_key:true};
        return reply(200,projectModel());
      }
    }
    if (lane[who] && !search && (pathname === controls || pathname === controls+'/recording_upload')) {
      const global = who === 'admin', scope = global ? 'global' : 'account';
      const row = () => ({...recording,...lane[who],has_fields:true,effective_enabled:global?null:lane[who].enabled && lane.admin.enabled,
        ready:global?null:true,readiness:global?null:'module_ready'});
      if (method === 'GET' && pathname === controls) return reply(200,{scope,modules:[row(),{...view,enabled:global,revision:1,
        has_fields:false, effective_enabled:global?null:false, ready:global?null:true,readiness:global?null:'view_available'}]});
      const detail = () => ({scope,...row(),fields:fieldsFor(who),values:values[who],
        apply_status:'host_not_wired',effective_revision:null,restart_required:global});
      if (method === 'GET' && pathname === controls+'/recording_upload') return reply(200,detail());
      if (method === 'PUT' && pathname === controls+'/recording_upload') {
        if (body.expected_revision !== lane[who].revision) return reply(409,{code:'module_revision_conflict'});
        if (body.values && Object.keys(body.values).sort().join() !== Object.keys(fieldsFor(who)).sort().join()) {
          unexpected.push('invalid parameter scope or keys'); return reply(422,{code:'invalid_input'});
        }
        if (body.values) values[who] = body.values;
        lane[who] = {enabled:body.enabled,revision:lane[who].revision+1};
        if (dropModuleResponse) { dropModuleResponse = false; return loseResponse(); }
        return reply(200,detail());
      }
    }
    unexpected.push([who,method,pathname]); reply(403,{code:'forbidden'});
  });
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  t.after(() => { server.close(); server.closeAllConnections(); });
  origin = `http://127.0.0.1:${server.address().port}`;
  const cache = path.join(os.homedir(),'.cache/ms-playwright');
  const chrome = process.env.EAR_CHROME || path.join(cache,fs.readdirSync(cache).filter(n => n.startsWith('chromium_headless_shell')).sort().pop(),
    'chrome-headless-shell-linux64/chrome-headless-shell');
  const profile = fs.mkdtempSync(path.join(os.tmpdir(),'ear-production-settings-'));
  const proc = spawn(chrome,['--no-sandbox','--disable-gpu','--disable-background-networking','--disable-component-update',
    '--disable-sync','--remote-debugging-address=127.0.0.1','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],{stdio:['ignore','ignore','pipe']});
  t.after(async () => {
    if (proc.exitCode === null && proc.signalCode === null) await new Promise(resolve => { proc.once('close',resolve); proc.kill(); });
    fs.rmSync(profile,{recursive:true,force:true});
  });
  const debug = await new Promise((resolve,reject) => {
    const timeout = setTimeout(() => reject(Error('Chromium startup timeout')),10000);
    proc.once('error',error => { clearTimeout(timeout); reject(error); });
    proc.stderr.on('data',chunk => {
      const match = /DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/.exec(chunk);
      if (match) { clearTimeout(timeout); resolve(match[1]); }
    });
  });
  const tabs = await (await fetch(`http://127.0.0.1:${debug}/json`)).json();
  const c = cdp(tabs.find(tab => tab.type === 'page').webSocketDebuggerUrl); await c.ready;
  t.after(() => c.close());
  c.on(({method,params}) => {
    if (method === 'Runtime.exceptionThrown' || (method === 'Log.entryAdded' && /Content Security Policy|Refused to/.test(params.entry.text))) browserErrors.push(params);
    if (method === 'Network.requestWillBeSent' && !params.request.url.startsWith(origin+'/')) browserErrors.push(params.request.url);
  });
  for (const domain of ['Page','Runtime','Log','Network']) await c.send(domain+'.enable');
  const run = async expression => {
    const {result,exceptionDetails} = await c.send('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});
    assert.equal(exceptionDetails,undefined,JSON.stringify(exceptionDetails)); return result.value;
  };
  const until = async (expression,label) => {
    for (let i=0;i<150;i++) { if (await run(expression)) return; await sleep(25); }
    assert.fail(label);
  };
  await c.send('Page.navigate',{url:origin+'/results/?view=settings&item=preprocessing-modules'});
  await until('document.querySelector("#account-settings-panel:not([hidden]) #connect-form:not([hidden])")?.checkVisibility()', 'ordinary sign-in');
  await run(`window.id = name => document.getElementById(name);
    window.link = item => document.querySelector('#results-settings-nav a[href$="item=' + item + '"]');
    window.signIn = value => { id('token').value = value; id('connect-form').requestSubmit(); };
    window.switchLane = () => { link('account').click(); id('multiuser-switch').click(); };
    window.row = (panel, module = 'recording_upload') => id(panel).querySelector('[data-policy-module="' + module + '"]');
    window.param = (panel, key) => row(panel).querySelector('[data-policy-field="' + key + '"]');
    window.saveParams = panel => row(panel).querySelector('form').requestSubmit();
    window.select = value => { id('account-model-base').value = value; id('account-model-base').dispatchEvent(new Event('change')); };
    window.admin = value => { id('global-module-token').value = value; id('global-module-connect').requestSubmit(); };
    window.held = null;
    const realFetch = window.fetch.bind(window);
    window.fetch = async (url, init) => {
      const response = await realFetch(url, init);
      if (!held || held.url !== url || held.release) return response;
      const gate = held, body = await response.json();
      return {ok:response.ok,status:response.status,json:() => new Promise(resolve => {
        gate.signal = init.signal; gate.release = () => resolve(body);
      })};
    };`);
  assert.ok(await run(`!link('global-module-controls') && !link('model-gateway') && !document.querySelector('.icon-rail [href*="module-controls"]')`));
  await run(`signIn(${JSON.stringify(token.A)})`);
  const ordinary = 'results-preprocessing-modules', global = 'global-module-content';
  const recordingRow = `row('${ordinary}')`, globalRow = `row('${global}')`;
  await until(`${recordingRow}?.textContent.includes('模块已就绪')`, 'readiness is shown even when the account toggle is off');
  assert.ok(await run(`${recordingRow}.textContent.includes('已停用') && ${recordingRow}.textContent.includes('未启用') && !row('${ordinary}','activity_notes')`));
  const panelStatus = `id('${ordinary}').querySelector('[role=status]').textContent`;
  const reread = `id('${ordinary}').querySelector('.production-settings > button').click()`;
  const field = key => `param('${ordinary}','${key}')`;
  assert.ok(await run(`${field('count')}.value === '2' && !${field('flag')}.checked && !${field('moss_device')} &&
    ${recordingRow}.textContent.includes('当前未应用') && !${recordingRow}.textContent.includes('需重启')`));
  await run(`${field('count')}.value = '1.5'; saveParams('${ordinary}')`);
  assert.ok(await run(`${panelStatus}.includes('符合类型和范围')`));
  assert.equal(calls.filter(call => call.method === 'PUT').length,0);
  lane.A.revision++;
  values.A.count = 3;
  await run(`${field('count')}.value = '4'; saveParams('${ordinary}')`);
  await until(`${panelStatus}.includes('修订已变化') && ${field('count')}.disabled && ${field('count')}.value === '2'`, 'conflict preserves only the confirmed values and locks edits');
  assert.equal(calls.filter(call => call.method === 'PUT').length,1);
  await run(reread);
  await until(`${recordingRow} && ${field('count')}.value === '3'`, 'fresh detail after conflict');
  await run(`${field('count')}.value = '4'; ${field('flag')}.click(); ${field('ratio')}.value = '0.5';
    ${field('note')}.value = '新的'; saveParams('${ordinary}')`);
  await until(`${panelStatus}.includes('已保存模块参数') && ${recordingRow}.textContent.includes('已停用') &&
    ${recordingRow}.textContent.includes('当前未应用')`, 'typed save does not enable or apply the module');
  dropModuleResponse = true;
  await run(`${field('ratio')}.value = '0.75'; saveParams('${ordinary}')`);
  await until(`${panelStatus}.includes('无法确认') && ${field('ratio')}.disabled && ${field('ratio')}.value === '0.5'`, 'lost write response leaves last confirmed parameters locked');
  await run(reread);
  await until(`${recordingRow} && ${field('ratio')}.value === '0.75'`, 're-read discovers the committed change');
  await run(`${recordingRow}.querySelector('button').click()`);
  await until(`${recordingRow}?.querySelector('button').textContent === '停用'`, 'account toggle saved');
  assert.deepEqual(calls.filter(call => call.method === 'PUT').map(({who,body}) => [who,body]),
    [['A',{enabled:false,expected_revision:1,values:{flag:false,count:4,ratio:0.25,note:'first'}}],
     ['A',{enabled:false,expected_revision:2,values:{flag:true,count:4,ratio:0.5,note:'新的'}}],
     ['A',{enabled:false,expected_revision:3,values:{flag:true,count:4,ratio:0.75,note:'新的'}}],
     ['A',{enabled:true,expected_revision:4}]]);

  await run(`link('model-gateway').click()`);
  await until(`id('account-model-form').checkVisibility()`, 'personal profile uses its own panel');
  assert.ok(await run(`id('results-model-setting-model-gateway').hidden && !id('account-model-key').value &&
    [...id('account-model-base').options].slice(1).every(o => o.value.startsWith('https://')) && !id('account-model-base').value`));
  await run(`select(${JSON.stringify(base)}); id('account-model-name').value = 'fixture-model';
    id('account-model-key').value = 'draft-secret'; id('account-model-clear').click(); id('account-model-form').requestSubmit();`);
  assert.ok(await run(`!id('account-model-key').value && id('account-model-key').required`));
  assert.equal(calls.filter(call => call.pathname === modelPath && call.method === 'PUT').length,0);
  await run(`id('account-model-key').value = 'test-provider-one'; id('account-model-form').requestSubmit();`);
  const savedStatus = `id('account-model-status').textContent.includes('已保存')`;
  await until(savedStatus, 'initial key write');
  assert.ok(await run(`!id('account-model-key').value && !id('account-model-key').checkVisibility()`));
  await run(`id('account-model-name').value = 'fixture-next'; id('account-model-form').requestSubmit();`);
  await until(savedStatus, 'same URL can save without sending a key');
  await run(`id('account-model-replace').click(); id('account-model-key').value = 'test-provider-two';
    id('account-model-form').requestSubmit();`);
  await until(savedStatus, 'explicit key replacement');
  assert.deepEqual(calls.filter(call => call.pathname === modelPath && call.method === 'PUT').map(call => call.body),[
    {expected_revision:1,base_url:base,model:'fixture-model',api_key:'test-provider-one'},
    {expected_revision:2,base_url:base,model:'fixture-next'},
    {expected_revision:3,base_url:base,model:'fixture-next',api_key:'test-provider-two'}
  ]);
  await run(`select(${JSON.stringify(other)}); id('account-model-name').value = 'fixture-rejected';
    id('account-model-key').value = 'test-provider-rejected'; id('account-model-form').requestSubmit();`);
  await until(`id('account-model-status').textContent.includes('输入不符合要求')`, 'sanitized validation error');
  assert.ok(await run(`!id('account-model-key').value && id('account-model-form').hidden && !document.body.textContent.includes('test-provider-')`));
  approved = [other];
  await run(`id('account-model-refresh').click()`);
  await until(`id('account-model-summary').textContent.includes('配置不可用')`, 'an unapproved saved base is not offered');
  assert.ok(await run(`id('account-model-base').options.length === 2 && id('account-model-key').required && !id('account-model-base').value`));
  await run(`select(${JSON.stringify(other)}); id('account-model-name').value = 'fixture-migrated';
    id('account-model-key').value = 'test-provider-three'; id('account-model-form').requestSubmit();`);
  await until(savedStatus, 'provider migration saves a new key');
  const clearSaved = `id('account-model-clear-saved')`;
  const modelStatus = `id('account-model-status').textContent`;
  const clearProfiles = () => calls.filter(call => call.pathname === modelPath && call.body?.clear).map(call => call.body);
  await run(`window.confirm = question => { window.clearQuestion = question; return false; }; ${clearSaved}.click()`);
  assert.ok(await run(`clearQuestion.includes('新的个人网关请求将不可用') && ${clearSaved}.checkVisibility()`));
  assert.deepEqual(clearProfiles(),[]);
  saved.revision++;
  saved.model = 'fixture-concurrent';
  await run(`window.confirm = () => true; ${clearSaved}.click()`);
  await until(`${modelStatus}.includes('修订已变化') && ${clearSaved}.disabled && id('account-model-name').value === 'fixture-migrated'`, 'stale clear preserves confirmed profile and requires refresh');
  await run(`id('account-model-refresh').click()`);
  await until(`!${clearSaved}.disabled && id('account-model-name').value === 'fixture-concurrent'`, 're-read changed saved profile');
  dropClearResponse = true;
  await run(`${clearSaved}.click()`);
  await until(`${modelStatus}.includes('无法确认') && ${clearSaved}.disabled && id('account-model-name').value === 'fixture-concurrent'`, 'ambiguous clear is not reported as success');
  await run(`id('account-model-refresh').click()`);
  const emptyProfile = `id('account-model-form').checkVisibility() && ${clearSaved}.hidden &&
    !id('account-model-name').value && !id('account-model-base').value && id('account-model-key').required`;
  await until(emptyProfile, 're-read finds the clear tombstone');
  await run(`select(${JSON.stringify(other)}); id('account-model-name').value = 'fixture-reconfigured'; id('account-model-form').requestSubmit()`);
  assert.equal(saved.has_api_key,false);
  await run(`id('account-model-key').value = 'test-provider-four'; id('account-model-form').requestSubmit()`);
  await until(savedStatus, 'configure after clear uses the tombstone revision and a new key');
  assert.equal(calls.filter(call => call.pathname === modelPath && call.method === 'PUT').at(-1).body.expected_revision,7);
  await run(`${clearSaved}.click()`);
  await until(`${modelStatus}.includes('已清除') && ${emptyProfile}`, 'confirmed clear removes the saved profile and requires a new key');
  assert.deepEqual(clearProfiles(),[5,6,8].map(expected_revision => ({clear:true,expected_revision})));
  approved = []; allowPublic = true;
  await run(`id('account-model-refresh').click()`);
  await until(`id('account-model-public-base').checkVisibility() && id('account-model-base').disabled`, 'public mode shows an editable HTTPS base, even without a list');
  const custom = 'https://custom.example.com/v1';
  await run(`id('account-model-public-base').value = '${custom}'; id('account-model-public-base').dispatchEvent(new Event('input'));
    id('account-model-name').value = 'public-fixture'; id('account-model-key').value = 'test-public-key'; id('account-model-form').requestSubmit()`);
  await until(savedStatus, 'custom endpoint saved');
  assert.equal(saved.base_url,custom);
  assert.ok(await run(`!id('account-model-key').value && !id('account-model-key').checkVisibility()`));
  const countBeforeChange = calls.filter(call => call.pathname === modelPath && call.method === 'PUT').length;
  await run(`id('account-model-public-base').value = 'https://another.example.com/v1'; id('account-model-public-base').dispatchEvent(new Event('input'));
    id('account-model-form').requestSubmit()`);
  assert.ok(await run(`id('account-model-key').required && !id('account-model-key').value && !id('account-model-form').checkValidity()`));
  assert.equal(calls.filter(call => call.pathname === modelPath && call.method === 'PUT').length,countBeforeChange);

  await run(`link('global-module-controls').click()`);
  const beforeAdmin = calls.length;
  assert.ok(await run(`id('global-module-connect').checkVisibility() && !${globalRow} && !id('global-module-token').value`));
  await run(`admin(${JSON.stringify(token.A)})`);
  await until(`id('${global}').textContent.includes('权限不足')`, 'ordinary key is not accepted as an admin key');
  assert.deepEqual(calls.slice(beforeAdmin).map(({who,pathname}) => [who,pathname]),[['A','/v1/me']]);
  await run(`admin(${JSON.stringify(token.admin)})`);
  await until(`${globalRow}?.textContent.includes('全局禁止')`, 'admin list uses the independent bearer');
  assert.ok(await run(`!${globalRow}.textContent.includes('运行状态') && !${globalRow}.textContent.includes('账号开关') && !id('global-module-token').value`));
  assert.ok(await run(`!param('${global}','count') && param('${global}','moss_device').tagName === 'SELECT' &&
    param('${global}','moss_device').value === 'cuda' && param('${global}','ecapa_device').value === 'cpu' &&
    ${globalRow}.textContent.includes('仅重启现有模块不会应用')`));
  await run(`param('${global}','moss_device').value = 'cpu'; saveParams('${global}')`);
  await until(`id('${global}').textContent.includes('已保存模块参数') && param('${global}','moss_device').value === 'cpu'`, 'global scoped values saved');
  await run(`${globalRow}.querySelector('button').click()`);
  await until(`${globalRow}?.querySelector('button').textContent === '全局允许'`, 'global ceiling saved');
  assert.deepEqual(calls.filter(call => call.method==='PUT' && call.who==='admin').map(call => call.body),[
    {enabled:true,expected_revision:1,values:{moss_device:'cpu',ecapa_device:'cpu',panns_device:'cpu',resident:true,split_threshold:1,
      auto_process:true,speech_enabled:true,speech_auto_process:true,ambient_enabled:true,ambient_auto_process:true,
      dynamic_tokens:true,tokens_per_second:32,max_new_tokens:2048}},
    {enabled:false,expected_revision:2}]);
  await run(`held = {url:${JSON.stringify(controls+'/recording_upload')}}; id('${global}').querySelector('.production-settings > button').click()`);
  await until(`typeof held.release === 'function'`, 'admin response body buffered');
  await run(`switchLane(); signIn(${JSON.stringify(token.B)})`);
  await until(`document.querySelector('.reader').textContent.includes('请从导航栏选择页面')`, 'second account workspace');
  await run(`id('settings-link').click()`);
  await until(`!!link('preprocessing-modules')`, 'second account controls navigation');
  await run(`held.release(); held.previousSignal = held.signal; link('preprocessing-modules').click();`);
  await until(`${recordingRow} && ${field('note')}.value === 'B only'`, 'B sees only its own typed values after a late admin detail');
  assert.ok(await run(`!${field('moss_device')} && held.previousSignal.aborted`));
  await run(`link('global-module-controls').click();`);
  assert.ok(await run(`held.signal.aborted && id('global-module-connect').checkVisibility() && !id('global-module-token').value && !${globalRow} && !link('model-gateway')`));
  await run(`switchLane(); signIn(${JSON.stringify(token.A)})`);
  await until(`document.querySelector('.reader').textContent.includes('请从导航栏选择页面')`, 'return to initial account');
  await run(`id('settings-link').click()`);
  await until(`!!link('model-gateway')`, 'profile visible only for mapped account');
  await run(`link('preprocessing-modules').click()`);
  await until(`${recordingRow}?.textContent.includes('被全局策略阻止')`, 'saved account toggle survives global deny and readiness stays independent');
  assert.ok(await run(`${recordingRow}.textContent.includes('模块已就绪') && ${recordingRow}.textContent.includes('已启用')`));
  const refreshStart = calls.length;
  await run(`history.pushState({}, '', '/results/'); dispatchEvent(new PopStateEvent('popstate'));`);
  await until(`document.querySelector('.reader').textContent.includes('请从导航栏选择页面')`, 'leave settings and refresh policy-dependent business state');
  assert.deepEqual(calls.slice(refreshStart).map(({who,pathname}) => [who,pathname]).sort(),
    [['A','/v1/session'],['A','/v1/web-views']]);
  await run(`id('settings-link').click(); held = {url:${JSON.stringify(modelPath)}}; link('model-gateway').click();`);
  await until(`typeof held.release === 'function'`, 'personal response body buffered');
  await run(`switchLane(); held.release();`);
  assert.ok(await run(`held.signal.aborted && id('connect-form').checkVisibility() && !id('account-model-key').value &&
    !id('account-model-name').value && !id('account-model-base').options.length && !link('global-module-controls') &&
    !document.body.textContent.includes('fixture-reconfigured') && !sessionStorage.length && !localStorage.length && !document.cookie`));
  assert.deepEqual(unexpected,[]); assert.deepEqual(browserErrors,[]);
});

test('managed results browser: identity without a lane, account lifecycle, and same-bearer system settings',
  {skip:process.env.EAR_WORKSPACE_BROWSER!=='1', timeout:60000}, async t => {
  const accounts = '/v1/settings/accounts', system = '/v1/settings/system', runtime = '/v1/settings/account-runtime';
  const modulePath = system + '/module-controls', modelPath = system + '/model';
  const exchangeRoot = '/v1/admin/device-exchange/', publicOrigin = 'https://fixture.example.test';
  const direct = {url:null,quic_port:null,token_configured:false};
  let moduleIntent = {revision:0,enabled:false}, moduleReceipt = null;
  let exchange = {revision:0,allow_new_pairing:true,origin:'https://old.example.test',public_origin:publicOrigin,
    relay:direct,effective_relay:direct,restart_required:false};
  const tokens = {owner:'A'.repeat(43), pending:'U'.repeat(43), mapped:'M'.repeat(43)};
  const issued = 'C'.repeat(43), renewed = 'R'.repeat(43), stale = 'S'.repeat(43);
  const files = new Map([
    ['/results/','results.html'], ['/results/results.js','results.js'], ['/results/results.css','results.css'],
    ['/results/katex.min.js','katex.min.js'], ['/results/results-settings.js','results-settings.js'],
    ['/results/module-center.js','module-center.js'], ['/model-settings/model-settings.js','model-settings.js'],
    ['/workspace/workspace.js','workspace.js'], ...MODULE_ASSETS
  ]);
  const rows = new Map(Object.keys(tokens).map(subject => [subject, {subject,role:subject === 'owner' ? 'admin' : 'user',state:'active',revision:1}]));
  const policy = {id:'recording_upload',name:'Fixture recording',description:'Fixture',category:'preprocessing',
    enabled:true,effective_enabled:null,ready:null,readiness:null,revision:2,has_fields:true};
  // Use actual module identities/categories; the HTTP responses remain synthetic.
  const moduleRoot = path.dirname(preprocessing);
  const installed = ['client_support/raw_materials',
    'preprocessing/location','preprocessing/recording','applications/activity_notes','applications/sequential_records']
    .map(dir => require(path.join(moduleRoot,dir,'web/manifest.json')).metadata);
  const extensions = ['survey_capture','survey_decoder','survey_view'].map(id =>
    require(path.join(moduleRoot,'../tests/managed_extension_fixtures',id,'manifest.json')).metadata);
  const headless = {...policy,id:'fixture_headless',name:'无界面参数示例',category:'application'};
  const others = [...installed,...extensions].filter(row => row.id !== policy.id)
    .map(metadata => ({...policy,...metadata,has_fields:false}));
  const threshold = {type:'integer',label:'计数上限',description:'合成限定值',default:2,min:1,max:10,apply:'live'};
  let count = 2;
  const fields = Object.fromEntries(Object.entries(require(path.join(recordingWeb,'manifest.json')).settings.fields)
    .map(([key,{scope,...spec}]) => [key,spec]));
  let values = Object.fromEntries(Object.entries(fields).map(([key,spec]) => [key,spec.default]));
  const detail = () => ({scope:'global',...policy,fields,values,effective_revision:null,restart_required:true,apply_status:'scheduled_placement'});
  let accountGateway = false, ownerLane = false, settingFailure = 0;
  const policyPath = '/v1/settings/model-policy', approved = 'https://provider.example.test/v1';
  let sitePolicy = {revision:'a'.repeat(64),approved_base_urls:[approved],allow_public_https:false};
  const calls = [], unexpected = [], browserErrors = [];
  let aliases = true, conflict = true, unavailable = false, unsafeRow = false, purgeCap = false;
  let optIn = false, runtimeState = 'uninitialized', sessionReady = false, loseInitResponse = false, initError = null;
  let model = 'fixture-model', revision = 9007199254740993n;
  const reply = (res, code, data) => res.writeHead(code,{'Content-Type':'application/json',...HEADERS}).end(JSON.stringify(data));
  const server = http.createServer(async (req, res) => {
    const url = fixtureUrl(req), p = url.pathname, method = req.method;
    const file = files.get(p);
    const {authorization, cookie, referer, origin:requestOrigin} = req.headers;
    if (file) {
      if (authorization) unexpected.push('static bearer');
      const mime = file.endsWith('.css') ? 'text/css' : file.endsWith('.js') ? 'text/javascript' : 'text/html';
      return res.writeHead(200,{'Content-Type':mime+'; charset=utf-8',...HEADERS}).end(fs.readFileSync(path.resolve(STATIC,file)));
    }
    const actor = Object.keys(tokens).find(key => authorization === 'Bearer '+tokens[key]) ?? null;
    const fail = (status, code) => reply(res,status,{code});
    const reject = () => { unexpected.push({p,method,actor}); return fail(403,'unexpected'); };
    if (url.search || cookie || referer || (authorization && !actor) ||
        [...Object.values(tokens),issued,renewed,stale].some(token => req.url.includes(token))) return reject();
    let raw = '';
    for await (const chunk of req) raw += chunk;
    if (method !== 'GET' && (requestOrigin !== origin || req.headers['content-type'] !== 'application/json')) return reject();
    const body = raw ? JSON.parse(raw) : undefined;
    calls.push({p, method, actor, body, raw});
    if (p === '/v1/session' && method === 'GET') {
      if (actor === 'pending' && unavailable) return fail(503, 'account_directory_unavailable');
      if (actor && actor !== 'mapped' && !(actor === 'owner' && ownerLane) && !(actor === 'pending' && sessionReady)) return fail(503,'personal_lane_unavailable');
      return reply(res,200,{multiuser:true,test_no_auth:false,...(actor ? {account_module_controls:true} : {managed_accounts:true}),
        ...(actor === 'pending' || actor === 'owner' && ownerLane ? {account_model_settings:true} : !actor && optIn ? {managed_account_runtime:true} : {})});
    }
    if (optIn && p === runtime && actor && method === 'GET') {
      return reply(res,200,{state:actor === 'mapped' ? 'ready' : runtimeState});
    }
    if (optIn && p === runtime && actor === 'pending' && method === 'POST') {
      if (raw !== '{}' || runtimeState !== 'uninitialized') return reject();
      if (initError) return fail(503,initError);
      if (loseInitResponse) {
        loseInitResponse = false;
        return res.writeHead(202,{'Content-Type':'application/json','Content-Length':'99',Connection:'close',...HEADERS}).end('{');
      }
      runtimeState = 'pending';
      return reply(res,202,{state:runtimeState});
    }
    if (actor === 'owner' && ownerLane && method === 'GET') {
      if (p === '/v1/web-views') return reply(res,200,{modules:[{id:policy.id,system_settings:true,frontend:require(path.join(recordingWeb,'manifest.json')).frontend}]});
      if (p === '/v1/recording-uploads') return reply(res,200,{enabled:true,processing:false,items:[]});
      if (p === '/v1/settings/navigation') return reply(res,200,{groups:[{id:'core',label:'核心',items:[{id:'model-gateway',label:'模型网关'}]}]});
      if (p === '/v1/settings/account-model') return reply(res,200,{revision:1,configured:false,has_api_key:false,model:null,base_url:null,
        approved_base_urls:sitePolicy.approved_base_urls,allow_public_https:sitePolicy.allow_public_https});
    }
    if (actor === 'pending' && method === 'GET' && sessionReady) {
      if (p === '/v1/web-views') return reply(res,200,{modules:[]});
      if (p === '/v1/settings/navigation') return reply(res,200,{groups:[{id:'core',label:'核心',items:[
        {id:'preprocessing-modules',label:'预处理模块管理'},{id:'model-gateway',label:'大模型调用'}
      ]}]});
      if (p === '/v1/settings/module-controls') return reply(res,200,{scope:'account',modules:[]});
      if (p === '/v1/settings/account-model') return reply(res,200,{revision:1,configured:false,has_api_key:false,
        model:null,base_url:null,approved_base_urls:['https://provider.example.test/v1']});
    }
    if (p === '/v1/me' && actor && method === 'GET') return reply(res,200,{subject:actor,role:rows.get(actor).role});
    if (actor === 'mapped' && method === 'GET') {
      if (p === '/v1/web-views') return reply(res,200,{modules:[]});
      if (p === '/v1/settings/navigation') return reply(res,200,{groups:[]});
    }
    if (actor !== 'owner') return reject();
    if (p === policyPath) {
      if (!accountGateway) return fail(404,'not_found');
      if (method === 'PUT') {
        if (body.expected_revision !== sitePolicy.revision) return fail(409,'model_policy_conflict');
        const {approved_base_urls,allow_public_https} = body;
        sitePolicy = {revision:String.fromCharCode(sitePolicy.revision.charCodeAt(0)+1).repeat(64),approved_base_urls,allow_public_https};
      } else if (method !== 'GET') return reject();
      return reply(res,200,sitePolicy);
    }
    if (p === exchangeRoot+'module') {
      if (method === 'PUT') {
        if (body.action === 'enable' && body.revision === 0 && !moduleIntent.enabled) {
          moduleIntent = {revision:1,enabled:true};
        } else if (body.action === 'restart' && body.revision === 1 && moduleIntent.revision === 1) {
          moduleIntent = {revision:2,enabled:true};
        } else return reject();
      } else if (method !== 'GET') return reject();
      return reply(res,200,{...moduleIntent,observed:moduleReceipt});
    }
    if (p === exchangeRoot+'settings') {
      if (method === 'PUT') {
        if (body.revision !== exchange.revision || body.relay?.url !== 'https://relay.example.test' || body.relay.token_action !== 'replace' || body.relay.token !== 'synthetic-private') return reject();
        exchange = {...exchange,revision:1,relay:{url:body.relay.url,quic_port:body.relay.quic_port,token_configured:true},restart_required:true};
      } else if (method !== 'GET') return reject();
      return reply(res,200,exchange);
    }
    if (p === exchangeRoot+'check' && method === 'POST' && raw === '{}') return reply(res,200,{service:'running',origin:exchange.origin,public_origin:publicOrigin,
      relay:'disabled',admission:'not_applicable',end_to_end:'not_tested'});
    if (p === accounts && method === 'GET') {
      return reply(res,200,{purge_enabled:purgeCap,accounts:[...rows.values()].map(row => unsafeRow && row.subject === 'mapped' ? {...row,revision:2147483648} : row)});
    }
    if (p === accounts && method === 'POST') {
      const row = {...body,state:'active',revision:1}; rows.set(row.subject,row);
      return reply(res,201,{account:row,credential:row.subject === 'late' ? stale : issued});
    }
    const target = /^\/v1\/settings\/accounts\/([a-z0-9_-]+)\/(role|disable|reenable|remove|purge)$/.exec(p);
    if (target) {
      const [,subject,action] = target, row = rows.get(subject);
      if (!row || (action === 'role' ? 'PUT' : 'POST') !== method || body?.expected_revision !== row.revision) return reject();
      if (action === 'disable' && conflict) { conflict = false; row.revision++; return fail(409,'account_revision_conflict'); }
      row.revision++;
      if (action === 'purge') {
        if (!purgeCap || body.confirm_subject !== subject) return reject();
        row.state = 'removed'; row.purge_state = 'pending'; return reply(res,202,row);
      }
      if (action === 'role') row.role = body.role;
      else row.state = {disable:'disabled',reenable:'active',remove:'removed'}[action];
      return reply(res,200,action === 'reenable' ? {account:row,credential:renewed} : row);
    }
    if (!aliases && p.startsWith(system + '/')) return fail(404,'not_found');
    if (p === modulePath && method === 'GET') return reply(res,200,{scope:'global',modules:[policy,...others,headless]});
    if (p === modulePath + '/' + headless.id) {
      if (method === 'PUT') {
        if (body.expected_revision !== headless.revision || body.enabled !== headless.enabled || body.values?.max !== 4) return reject();
        count = body.values.max; headless.revision++;
      } else if (method !== 'GET') return reject();
      return reply(res,200,{scope:'global',...headless,fields:{max:threshold},values:{max:count},effective_revision:null,restart_required:false,apply_status:'host_not_wired'});
    }
    if (p === modulePath + '/' + policy.id) {
      if (settingFailure) return fail(settingFailure,'fixture_error');
      if (method === 'PUT') {
        if (body.expected_revision !== policy.revision || body.enabled !== false) return reject();
        if (body.values) values = body.values;
        policy.enabled = body.enabled; policy.revision++;
      } else if (method !== 'GET') return reject();
      return reply(res,200,detail());
    }
    if (p === modelPath) {
      if (accountGateway) return method === 'GET' ? reply(res,200,{mode:'account'}) : reject();
      if (method === 'PUT') {
        if (raw !== `{"model":"next-model","revision":${revision}}`) return reject();
        model = body.model; revision++;
      } else if (method !== 'GET') return reject();
      return res.writeHead(200,{'Content-Type':'application/json',...HEADERS}).end(`{"model":"${model}","revision":${revision}}`);
    }
    return reject();
  });
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  t.after(() => { server.close(); server.closeAllConnections(); });
  const origin = `http://127.0.0.1:${server.address().port}`;
  const cache = path.join(os.homedir(),'.cache/ms-playwright');
  const chrome = process.env.EAR_CHROME || path.join(cache,fs.readdirSync(cache).filter(name => name.startsWith('chromium_headless_shell')).sort().pop(),
    'chrome-headless-shell-linux64/chrome-headless-shell');
  const profile = fs.mkdtempSync(path.join(os.tmpdir(),'ear-managed-browser-'));
  const proc = spawn(chrome,['--no-sandbox','--disable-gpu','--disable-background-networking','--disable-component-update',
    '--disable-sync','--remote-debugging-address=127.0.0.1','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],{stdio:['ignore','ignore','pipe']});
  t.after(async () => {
    if (proc.exitCode === null && proc.signalCode === null) await new Promise(resolve => { proc.once('close',resolve); proc.kill(); });
    fs.rmSync(profile,{recursive:true,force:true});
  });
  const debug = await new Promise((resolve,reject) => {
    const timeout = setTimeout(() => reject(Error('Chromium startup timeout')),10000);
    proc.once('error',error => { clearTimeout(timeout); reject(error); });
    proc.stderr.on('data',chunk => {
      const match = /DevTools listening on ws:\/\/127\.0\.0\.1:(\d+)/.exec(chunk);
      if (match) { clearTimeout(timeout); resolve(match[1]); }
    });
  });
  const tabs = await (await fetch('http://127.0.0.1:'+debug+'/json')).json();
  const c = cdp(tabs.find(tab => tab.type === 'page').webSocketDebuggerUrl); await c.ready;
  t.after(() => c.close());
  c.on(event => {
    if (event.method === 'Runtime.exceptionThrown' ||
        (event.method === 'Log.entryAdded' && /Content Security Policy|Refused to/.test(event.params.entry.text))) browserErrors.push(event.method);
  });
  for (const domain of ['Page','Runtime','Log']) await c.send(domain+'.enable');
  const run = async expression => {
    const {result,exceptionDetails} = await c.send('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});
    assert.equal(exceptionDetails,undefined,JSON.stringify(exceptionDetails)); return result.value;
  };
  const until = async (expression,label) => {
    for (let i=0;i<120;i++) { if (await run(expression)) return; await sleep(25); }
    assert.fail(label);
  };
  await c.send('Page.navigate',{url:origin+'/results/'});
  await until('document.getElementById("connect-form")?.checkVisibility()', 'managed login');
  const installHelpers = () => run(`window.id = key => document.getElementById(key);
    window.enter = token => { id('token').value = token; id('connect-form').requestSubmit(); };
    window.link = key => document.querySelector('#results-settings-nav #' + key + '-link');
    window.row = subject => document.querySelector('[data-managed-subject="'+subject+'"]');
    window.action = (subject, key) => row(subject)?.querySelector('[data-account-action="'+key+'"]');
    window.credential = () => id('managed-credential').value;
    window.create = subject => { id('managed-subject').value = subject; id('managed-create').requestSubmit(); };
    window.confirmations = []; window.confirm = message => { confirmations.push(message); return window.allowRemove === true; };`);
  await installHelpers();
  const login = who => run(`enter(${JSON.stringify(tokens[who])})`);
  const noManagement = `!link('device-exchange') && !link('managed-accounts') && !link('system-model') && !link('model-policy') && !link('global-module-controls') && !link('system-parameters-recording_upload') && !link('system-parameters-fixture_headless')`;
  unavailable = true; await login('pending');
  await until(`id('connection-status').textContent.includes('暂时无法连接账号')`, 'other 503 is not a valid lane-less login');
  unavailable = false; await login('pending');
  await until(`id('managed-lane-status').checkVisibility() && id('multiuser-subject').textContent === 'pending'`, 'ordinary managed identity without a lane');
  assert.ok(await run(`${noManagement} && id('account-runtime').hidden`));
  await run(`id('multiuser-switch').click()`); await login('mapped');
  await until(`id('module-status')?.textContent.includes('请从导航栏')`, 'mapped managed account uses normal view discovery');
  await run(`id('settings-link').click()`);
  await until(`id('multiuser-subject').textContent === 'mapped'`, 'mapped identity');
  assert.ok(await run(`${noManagement} && id('managed-lane-status').hidden`));
  await run(`id('multiuser-switch').click()`); await login('owner');
  await until(`id('managed-lane-status').checkVisibility() && link('managed-accounts')?.checkVisibility()`, 'admin without a lane can manage settings');
  assert.ok(await run(`id('managed-current-role').textContent.includes('管理员')`));
  await run(`link('device-exchange').click()`);
  await until(`id('exchange-enable').checkVisibility() && !id('exchange-enable').disabled`, 'disabled module can be enabled without its worker');
  await run(`id('exchange-enable').click()`);
  await until(`id('exchange-lifecycle-status').textContent.includes('等待宿主')`, 'a requested start is not a ready worker');
  assert.ok(await run(`!id('exchange-content').checkVisibility()`));
  moduleReceipt = {...moduleIntent};
  await run(`id('exchange-refresh').click()`);
  await until(`id('exchange-content').checkVisibility() && !id('exchange-fields').disabled`, 'instance settings load without a personal data environment');
  assert.ok(await run(`id('exchange-warning').checkVisibility() && !id('exchange-relay-fields').checkVisibility() && id('exchange-public').textContent === '${publicOrigin}'`));
  await run(`const select = (name,val) => { const el = id(name); el.value=val; el.dispatchEvent(new Event('change')); };
    select('exchange-mode','custom'); id('exchange-url').value='https://relay.example.test'; id('exchange-advanced').open=true;
    select('exchange-action','replace'); id('exchange-key').value='synthetic-private'; id('exchange-save').click();`);
  await until(`id('exchange-apply').textContent.includes('待重启') && !id('exchange-fields').disabled`, 'saved relay distinct from current connection');
  assert.ok(await run(`id('exchange-effective').textContent.includes('不使用中继') && !id('exchange-key').value &&
    !document.body.innerHTML.includes('synthetic-private') && !location.href.includes('synthetic-private') && !sessionStorage.length && !localStorage.length`));
  await run(`id('exchange-check').click()`);
  await until(`id('exchange-report').textContent.includes('未测试')`, 'running route diagnostics are distinct from end-to-end checks');
  assert.ok(await run(`id('exchange-report').textContent.includes('未使用中继') && id('exchange-report').textContent.includes('地址配置不一致')`));
  assert.equal(moduleIntent.revision,1);
  await run(`window.allowRemove=true; id('exchange-save-apply').click()`);
  await until(`id('exchange-status').textContent.includes('等待模块')`, 'save and apply waits for device worker');
  for (let i=0; i<100 && moduleIntent.revision===1; i++) await sleep(20);
  assert.equal(moduleIntent.revision,2);
  moduleReceipt = {...moduleIntent};
  exchange = {...exchange,effective_relay:exchange.relay,restart_required:false};
  await until(`id('exchange-status').textContent.includes('已保存并应用') && id('exchange-effective').textContent.includes('relay.example.test')`, 'verified applied relay');
  assert.equal(calls.filter(call=>call.p===exchangeRoot+'settings' && call.method==='PUT').length,1);
  await run(`window.allowRemove=false; confirmations.length=0;`);
  unsafeRow = true; await run(`link('managed-accounts').click()`);
  await until(`id('managed-accounts-status').textContent.includes('暂时无法读取') && id('managed-create').hidden`, 'invalid CAS revision disables writes');
  unsafeRow = false; await run(`id('managed-refresh').click()`);
  await until(`row('owner') && !id('managed-create-button').disabled`, 'directory loaded');
  await run(`create('new_user')`);
  await until(`row('new_user') && credential() === '${issued}'`, 'credential shown once in readonly input');
  assert.ok(await run(`id('managed-credential').readOnly && !document.body.innerHTML.includes('${issued}') && !location.href.includes('${issued}') &&
    localStorage.length === 0 && sessionStorage.length === 0 && document.cookie === ''`));
  await run(`action('new_user','role').click()`);
  await until(`row('new_user').querySelector('p').textContent.startsWith('管理员') && !credential()`, 'promote, clearing prior issuance');
  await run(`action('new_user','role').click()`);
  await until(`row('new_user').querySelector('p').textContent.startsWith('普通账号')`, 'demote');
  await run(`action('new_user','disable').click()`);
  await until(`id('managed-accounts-status').textContent.includes('修订已变化') && action('new_user','disable').disabled`, 'revision conflict is not blindly retried');
  await run(`id('managed-refresh').click()`);
  await until(`!action('new_user','disable').disabled`, 'reload fresh revision');
  await run(`action('new_user','disable').click()`);
  await until(`action('new_user','reenable')`, 'disable');
  await run(`action('new_user','reenable').click()`);
  await until(`credential() === '${renewed}'`, 'reenable rotates the token');
  await run(`action('new_user','remove').click()`);
  assert.ok(await run(`confirmations.length === 1 && confirmations[0].includes('保留个人数据') && !!action('new_user','remove')`));
  assert.equal(calls.filter(call => call.p.endsWith('/remove')).length,0);
  await run(`window.allowRemove = true; action('new_user','remove').click()`);
  await until(`row('new_user').textContent.includes('已永久移除（保留数据）') && !credential()`, 'confirmed tombstone');
  assert.ok(await run(`row('new_user').querySelectorAll('button').length === 0`));
  purgeCap = true;
  await run(`id('managed-refresh').click()`);
  await until(`!!action('new_user','purge') && !action('owner','remove')`, 'delete is discoverable for legacy tombstone and active user');
  await run(`window.prompt = message => {window.danger = message; return 'wrong'}; action('new_user','purge').click()`);
  assert.ok(await run(`danger.includes('备份') && danger.includes('不可撤回')`));
  assert.equal(calls.filter(call => call.p.endsWith('/purge')).length,0);
  await run(`window.prompt = () => 'new_user'; action('new_user','purge').click()`);
  await until(`row('new_user').textContent.includes('在线数据待清理') && !action('new_user','purge')`, '202 is not completed');
  rows.get('new_user').purge_state = 'failed';
  await run(`id('managed-refresh').click()`);
  await until(`action('new_user','purge')?.textContent.includes('重试')`, 'incomplete deletion can be retried');
  await run(`action('new_user','purge').click()`);
  await until(`row('new_user').textContent.includes('在线数据待清理')`, 'retry queues a fresh request');
  rows.get('new_user').purge_state = 'completed';
  await run(`id('managed-refresh').click()`);
  await until(`!row('new_user') && !!row('owner') && id('managed-accounts-status').textContent.includes('在线数据已清除（不含备份）')`, 'host-confirmed deletion removes only that account from management');
  await run(`id('managed-refresh').click()`);
  await until(`id('managed-accounts-status').textContent === '已读取账号。' && !row('new_user') && !!row('owner')`, 'historical completion receipts stay out of the list');
  await run(`link('global-module-controls').click()`);
  const policyRow = `document.querySelector('[data-policy-module="recording_upload"]')`;
  await until(`${policyRow}`, 'system module list + detail');
  assert.deepEqual(await run(`Array.from(id('global-module-content').querySelectorAll('[data-policy-module]'),node=>node.dataset.policyModule).sort()`),
    [policy.id,...others.map(row=>row.id),headless.id].sort());
  assert.ok(await run(`id('global-module-connect').hidden && id('global-module-disconnect').hidden && !${policyRow}.textContent.includes('运行状态')`));
  await run(`${policyRow}.querySelector('button').click()`);
  await until(`${policyRow}.textContent.includes('全局允许')`, 'global policy saved');
  await run(`link('system-model').click()`);
  await until(`id('system-model-revision').textContent === '9007199254740993'`, 'precise model revision loaded');
  await run(`id('system-model-input').value = 'next-model'; id('system-model-form').requestSubmit()`);
  await until(`id('system-model-revision').textContent === '9007199254740994'`, 'precise CAS model revision saved');
  aliases = false;
  await run(`link('global-module-controls').click()`);
  await until(`id('global-module-content').textContent.includes('未接通') && id('global-module-connect').hidden`, 'missing controls alias without second login');
  await run(`link('system-model').click()`);
  await until(`id('system-model-status').textContent.includes('未接通') && id('system-model-form').hidden`, 'missing model alias');
  await run(`link('model-policy').click()`);
  await until(`id('model-policy-status').textContent.includes('不支持') && id('model-policy-form').hidden`, 'unsupported host has no editor');
  await run(`link('managed-accounts').click()`);
  await until(`!id('managed-create').hidden`, 'account management independent of aliases');
  await run(`const nativeFetch = fetch;
    window.fetch = async (...args) => { const r = await nativeFetch(...args);
      if (args[0] !== '${accounts}' || args[1]?.method !== 'POST') return r;
      const data = await r.json();
      return {ok:true,json:() => new Promise(resolve => { window.finishIssuance = () => resolve(data); })}; };
    create('late');`);
  await until(`typeof finishIssuance === 'function'`, 'delay issuance after receiving the body');
  await run(`link('account-settings').click(); id('multiuser-switch').click(); enter('${tokens.mapped}'); finishIssuance();`);
  await until(`id('module-status')?.textContent.includes('请从导航栏')`, 'switch while issuance is in flight');
  assert.ok(await run(`!credential() && id('managed-issuance').hidden && id('managed-accounts-list').children.length === 0`));
  assert.equal(calls.filter(call => call.p === '/v1/session' && call.actor === null).length,1);
  assert.deepEqual(calls.filter(call => call.p.startsWith(accounts) && call.actor !== 'owner'),[]);
  assert.deepEqual(calls.filter(call => call.p.startsWith(system) && call.actor !== 'owner'),[]);
  assert.deepEqual(calls.filter(call => call.p === runtime),[]);
  assert.deepEqual(unexpected,[]); assert.deepEqual(browserErrors,[]);

  await t.test('recording module opens the admin-only CAS editor; account gateways never edit a shared model', async () => {
    aliases = true; accountGateway = true; ownerLane = true;
    await run(`id('settings-link').click(); link('account-settings').click(); id('multiuser-switch').click()`);
    await login('owner');
    await until(`document.querySelector('[data-module-view="recording"]')`, 'recording visible');
    await run(`document.querySelector('[data-module-view="recording"]').click()`);
    const direct = `id('results-module-content').querySelector('a[href$="item=system-parameters-recording_upload"]')`;
    await until(`${direct}?.checkVisibility()`, 'direct recording settings link');
    await run(`${direct}.click()`);
    const editor = `document.querySelector('[data-setting-id="system-parameters-recording_upload"]')`;
    const controls = `${editor}.querySelectorAll('select')`;
    await until(`${editor}.checkVisibility() && ${controls}.length === 3`, 'all declared device fields mounted');
    await run(`${editor}.querySelector('[data-policy-field="moss_device"]').value='cpu';
      ${editor}.querySelector('[data-policy-field="resident"]').checked=false;
      ${editor}.querySelector('[data-policy-field="split_threshold"]').value='2.5';
      ${editor}.querySelector('[data-policy-field="auto_process"]').checked=false;
      ${editor}.querySelector('[data-policy-field="dynamic_tokens"]').checked=false;
      ${editor}.querySelector('[data-policy-field="tokens_per_second"]').value='24';
      ${editor}.querySelector('[data-policy-field="max_new_tokens"]').value='512';
      ${editor}.querySelector('form').requestSubmit()`);
    await until(`${editor}.textContent.includes('已保存模块参数')`, 'confirmed admin save');
    assert.deepEqual(values,{moss_device:'cpu',ecapa_device:'cpu',panns_device:'cpu',resident:false,split_threshold:2.5,
      auto_process:false,speech_enabled:true,speech_auto_process:true,ambient_enabled:true,ambient_auto_process:true,
      dynamic_tokens:false,tokens_per_second:24,max_new_tokens:512});
    for (const [status,word] of [[503,'暂时无法读取'],[403,'权限不足'],[404,'未接通']]) {
      settingFailure = status;
      await run(`link('system-model').click(); link('system-parameters-recording_upload').click()`);
      await until(`${editor}.textContent.includes('${word}') && !${editor}.querySelector('form')`, 'closed editor on '+status);
    }
    settingFailure = 0;
    await run(`link('system-parameters-fixture_headless').click()`);
    const extra = `document.querySelector('[data-setting-id="system-parameters-fixture_headless"]')`;
    await until(`${extra}?.querySelector('[data-policy-field=max]')?.checkVisibility()`, 'headless unfamiliar module receives a system editor');
    await run(`${extra}.querySelector('input').value=4; ${extra}.querySelector('form').requestSubmit()`);
    await until(`${extra}.textContent.includes('已保存模块参数')`, 'unfamiliar module settings saved');
    assert.equal(count,4);
    await run(`history.pushState(null,'','/results/?view=settings&item=recording-system-settings'); dispatchEvent(new PopStateEvent('popstate'));`);
    await until(`${editor}.checkVisibility() && ${controls}.length === 3`, 'old recording settings bookmark remains valid');
    await run(`link('system-model').click()`);
    await until(`id('system-model-status').textContent.includes('按账号独立') && id('system-model-form').hidden && id('system-model-personal').checkVisibility()`, 'real account mode, no shared editor');
    await run(`id('system-model-personal').click()`);
    await until(`id('account-model-form').checkVisibility()`, 'own model settings via current login');
    assert.deepEqual(unexpected,[]); assert.deepEqual(browserErrors,[]);
    ownerLane = false;
  });

  await t.test('site model policy applies without re-login and the personal gateway rereads its allowed destinations', async () => {
    accountGateway = true; ownerLane = true;
    await c.send('Page.navigate',{url:origin+'/results/?view=settings&item=model-policy'});
    await until('document.getElementById("connect-form")?.checkVisibility()', 'policy deep link login');
    await installHelpers();
    const before = calls.filter(call => call.p === policyPath).length;
    await login('mapped');
    await until(`id('multiuser-subject').textContent === 'mapped' && ${noManagement}`, 'ordinary deep link falls back to account');
    assert.ok(await run(`id('results-model-policy').hidden && id('model-policy-form').hidden`));
    assert.equal(calls.filter(call => call.p === policyPath).length,before);
    await run(`id('multiuser-switch').click()`); await login('owner');
    await until(`document.querySelector('[data-module-view="recording"]')`, 'owner authenticated');
    await run(`id('settings-link').click()`);
    await until(`link('model-policy')?.checkVisibility()`, 'site policy visible only to managed administrator');
    const custom = 'https://approved.example.test/v1';
    const writes = () => calls.filter(call => call.p === policyPath && call.method === 'PUT').map(call => call.body);
    const openPolicy = async expected => {
      await run(`link('model-policy').click()`);
      await until(`id('model-policy-form').checkVisibility() && id('model-policy-mode').value === '${expected}'`, 'site editor '+expected);
    };
    const openPersonal = async () => {
      await run(`document.querySelector('#results-settings-nav a[href$="item=model-gateway"]').click()`);
      await until(`id('account-model-form').checkVisibility()`, 'fresh personal settings');
    };
    const status = `id('model-policy-status').textContent`;
    await openPolicy('list');
    assert.ok(await run(`location.search.includes('item=model-policy') && link('model-policy').getAttribute('aria-current') === 'page' &&
      id('model-policy-bases').value === '${approved}' && id('results-account-model').hidden &&
      !id('model-policy-form').querySelector('input') && id('model-policy-warning').innerText.includes('内网')`));
    await run(`window.choosePolicy = value => { id('model-policy-mode').value = value; id('model-policy-mode').dispatchEvent(new Event('change')); };
      window.allowRemove = true; id('model-policy-bases').value = 'https://user@host.example'; id('model-policy-save').click()`);
    assert.ok(await run(`document.activeElement === id('model-policy-bases') && id('model-policy-bases').getAttribute('aria-invalid') === 'true'`));
    assert.deepEqual(writes(),[]);
    await run(`id('model-policy-bases').value = '${custom}'; id('model-policy-save').click()`);
    await until(`${status}.includes('立即生效')`, 'allowlist saved');
    await openPersonal();
    assert.ok(await run(`id('account-model-base').options[1].value === '${custom}' && id('account-model-public-fields').hidden`));
    await openPolicy('list');
    await run(`choosePolicy('public'); id('model-policy-save').click()`);
    await until(`${status}.includes('立即生效')`, 'public mode with explicit exceptions');
    await openPersonal();
    assert.ok(await run(`id('account-model-public-base').checkVisibility() && id('account-model-base-options').options[0].value === '${custom}'`));
    await openPolicy('public');
    await run(`window.allowRemove = false; choosePolicy('off'); id('model-policy-save').click()`);
    assert.equal(writes().length,2);
    assert.ok(await run(`confirmations.at(-1).includes('清空') && id('model-policy-bases').value === '${custom}'`));
    sitePolicy = {revision:'d'.repeat(64),approved_base_urls:[approved],allow_public_https:false};
    await run(`window.allowRemove = true; id('model-policy-save').click()`);
    await until(`${status}.includes('重新读取') && id('model-policy-bases').value === '${approved}' && id('model-policy-mode').value === 'list'`, 'conflict reload');
    assert.equal(writes().length,3);
    await run(`choosePolicy('off'); id('model-policy-save').click()`);
    await until(`${status}.includes('立即生效') && id('model-policy-addresses').hidden`, 'site disabled');
    await openPersonal();
    assert.ok(await run(`id('account-model-save').disabled && id('account-model-summary').textContent.includes('关闭模型出口')`));
    assert.deepEqual(writes(),[
      {expected_revision:'a'.repeat(64),approved_base_urls:[custom],allow_public_https:false},
      {expected_revision:'b'.repeat(64),approved_base_urls:[custom],allow_public_https:true},
      {expected_revision:'c'.repeat(64),approved_base_urls:[],allow_public_https:false},
      {expected_revision:'d'.repeat(64),approved_base_urls:[],allow_public_https:false}
    ]);
    assert.ok(calls.filter(call => call.p === policyPath).every(call => call.actor === 'owner'));
    assert.deepEqual(unexpected,[]); assert.deepEqual(browserErrors,[]);
    ownerLane = false;
  });

  await t.test('opt-in runtime: explicit same-bearer init, polling, recheck, and stale responses', async () => {
    optIn = true;
    await c.send('Page.navigate',{url:origin+'/results/?view=settings&item=account'});
    await until('document.getElementById("connect-form")?.checkVisibility()', 'opt-in login');
    await installHelpers();
    assert.ok(await run(`!id('account-runtime').checkVisibility()`));
    const runtimeReads = () => calls.filter(call => call.p === runtime && call.method === 'GET');
    const writes = () => calls.filter(call => call.p === runtime && call.method === 'POST');
    const sessionReads = () => calls.filter(call => call.p === '/v1/session' && call.actor === 'pending');
    const logins = () => calls.filter(call => call.p === '/v1/me' && call.actor === 'pending');
    const init = `id('account-runtime-initialize')`, refresh = `id('account-runtime-refresh')`;
    const status = `id('account-runtime-status').textContent`, lane = `id('managed-lane-status').checkVisibility()`;
    const initEnabled = `${init}.checkVisibility() && !${init}.disabled`;
    const modelLink = `document.querySelector('#results-settings-nav a[href$="item=model-gateway"]')`;
    const controlsLink = `document.querySelector('#results-settings-nav a[href$="item=preprocessing-modules"]')`;
    // Successful authentication on a loopback-only computer is stronger
    // evidence of local reachability than the browser's external-network hint.
    await run(`Object.defineProperty(navigator,'onLine',{configurable:true,value:false})`);
    await login('pending');
    await until(`${initEnabled} && ${lane} && ${noManagement}`, 'local initialization works without external connectivity');
    await run(`delete navigator.onLine`);
    assert.equal(writes().length,0);
    const loginCount = logins().length, sessionCount = sessionReads().length;
    const eligible = calls.length;

    // A truncated HTTP response makes submission uncertain, not safe to retry automatically.
    loseInitResponse = true;
    await run(`${init}.click(); ${init}.click()`);
    await until(`${status}.includes('无法确认是否已提交') && ${init}.hidden && !${refresh}.disabled`, 'ambiguous POST locks init until GET');
    assert.equal(writes().length,1);
    const readCount = runtimeReads().length;
    await run(`Object.defineProperty(navigator,'onLine',{configurable:true,value:false}); dispatchEvent(new Event('offline'));
      ${refresh}.click(); ${init}.dispatchEvent(new MouseEvent('click'));`);
    assert.ok(await run(`${status}.includes('离线') && ${refresh}.disabled && ${lane}`));
    assert.equal(runtimeReads().length,readCount); assert.equal(writes().length,1);
    await run(`delete navigator.onLine; dispatchEvent(new Event('online'))`);
    await until(initEnabled, 'fresh GET is required before another explicit attempt');
    assert.equal(writes().length,1);

    initError = 'account_directory_unavailable';
    await run(`${init}.click()`);
    await until(`${status}.includes('无法确认是否已提交') && ${init}.hidden`, 'other 503 does not permit resubmission');
    await run(`${refresh}.click()`);
    await until(initEnabled, 'recheck confirms still uninitialized');
    initError = 'standby_slot_unavailable';
    await run(`${init}.click()`);
    await until(`${status} === '个人环境正在准备，尚未开通，请稍后再试' && ${initEnabled} && ${lane}`, 'standby exhaustion permits explicit retry, not personal access');
    assert.equal(writes().length,3);
    initError = null;
    await run(`${init}.click()`);
    await until(`${status}.includes('正在初始化') && ${init}.hidden && !${refresh}.disabled`, '202 pending keeps the lane closed');
    const pendingReads = runtimeReads().length;
    await run(`Object.defineProperty(document,'hidden',{configurable:true,value:true}); document.dispatchEvent(new Event('visibilitychange'));`);
    await sleep(2200);
    assert.equal(runtimeReads().length,pendingReads,'hidden document does not poll');
    assert.equal(sessionReads().length,sessionCount);
    await run(`delete document.hidden; document.dispatchEvent(new Event('visibilitychange'));`);
    await until(`${status}.includes('正在初始化') && !${refresh}.disabled`, 'visible document can resume');
    assert.equal(runtimeReads().length,pendingReads+1);

    runtimeState = 'ready';
    await until(`${status}.includes('请重新检查状态') && ${lane} && !${refresh}.disabled`, 'poll sees ready, but the authenticated session is still unavailable');
    assert.equal(sessionReads().length,sessionCount+1);
    assert.deepEqual(calls.slice(eligible).filter(call => ['/v1/web-views','/v1/settings/navigation'].includes(call.p)),[]);
    assert.ok(await run(`!${modelLink} && !${controlsLink}`));
    sessionReady = true;
    await run(`${refresh}.click()`);
    await until(`${status}.includes('已就绪') && !${lane} && ${modelLink} && ${controlsLink}`, 'same bearer unlocks fresh settings navigation');
    await run(`${modelLink}.click()`);
    await until(`id('account-model-form').checkVisibility()`, 'personal model uses authenticated capabilities');
    await run(`${controlsLink}.click()`);
    await until(`id('results-preprocessing-modules').checkVisibility() && id('results-preprocessing-modules').textContent.includes('没有')`, 'personal module controls use authenticated capabilities');
    assert.equal(sessionReads().length,sessionCount+2);
    assert.equal(logins().length,loginCount,'readiness must not reauthenticate with /v1/me');
    assert.deepEqual(writes().map(({actor,raw}) => [actor,raw]),Array(4).fill(['pending','{}']));
    assert.ok(await run(noManagement));

    sessionReady = false; runtimeState = 'pending';
    await run(`link('account-settings').click(); id('multiuser-switch').click()`);
    await login('pending');
    await until(`${status}.includes('正在初始化') && !${refresh}.disabled`, 'pending account has a poll scheduled');
    const beforeSignout = runtimeReads().length;
    await run(`id('multiuser-switch').click()`);
    await sleep(2200);
    assert.equal(runtimeReads().length,beforeSignout,'signed-out page does not poll');
    assert.ok(await run(`id('connect-form').checkVisibility() && !id('account-runtime').checkVisibility()`));

    // Buffer a ready response body so abort alone cannot prevent its delivery.
    runtimeState = 'blocked';
    await login('pending');
    await until(`${status}.includes('请联系管理员') && ${init}.hidden`, 'blocked state never offers init');
    const bufferNext = method => run(`{
      delete window.heldRuntime;
      const native = fetch;
      window.fetch = async (path, options) => {
        const res = await native(path,options);
        if (path !== '${runtime}' || options.method !== '${method}' || options.headers.Authorization !== 'Bearer ${tokens.pending}') return res;
        window.fetch = native;
        const data = await res.json();
        return {ok:res.ok,status:res.status,json:() => new Promise(resolve => {
          window.heldRuntime = {signal:options.signal,finish:() => resolve(data)};
        })};
      };
    }`);
    await bufferNext('GET');
    runtimeState = 'ready';
    await run(`${refresh}.click()`);
    await until(`!!window.heldRuntime`, 'old account runtime response buffered');
    const oldSessions = sessionReads().length;
    await run(`id('multiuser-switch').click(); enter('${tokens.mapped}'); heldRuntime.finish()`);
    await until(`id('module-status')?.textContent.includes('请从导航栏')`, 'new account remains independently connected');
    assert.ok(await run(`heldRuntime.signal.aborted && !id('account-runtime').checkVisibility()`));
    assert.equal(sessionReads().length,oldSessions,'late ready must not re-read the old account session');
    await run(`id('settings-link').click()`);
    await until(`id('multiuser-subject').textContent === 'mapped' && ${status}.includes('已就绪')`, 'mapped account sees only its own state');
    assert.ok(await run(`${init}.hidden && !${modelLink} && ${noManagement}`));

    // A buffered POST rejection from the previous login cannot reopen a blocked account.
    await run(`id('multiuser-switch').click()`);
    runtimeState = 'uninitialized'; initError = 'standby_slot_unavailable';
    await login('pending');
    await until(initEnabled, 'request may be attempted');
    await bufferNext('POST');
    await run(`${init}.click()`);
    await until('!!window.heldRuntime', 'old POST rejection buffered');
    await run(`id('multiuser-switch').click()`);
    runtimeState = 'blocked';
    await login('pending');
    await until(`${status}.includes('请联系管理员')`, 'new login sees a blocked account');
    await run(`heldRuntime.finish()`);
    await run(`${init}.dispatchEvent(new MouseEvent('click'))`);
    assert.ok(await run(`heldRuntime.signal.aborted && ${init}.hidden && ${status}.includes('请联系管理员')`));
    assert.equal(writes().length,5);
    assert.ok(calls.slice(eligible).every(call => !call.p.startsWith(accounts) && !call.p.startsWith(system)));
    assert.ok(calls.slice(eligible).filter(call => call.p === runtime).every(call => call.actor === 'pending' || call.actor === 'mapped'));
    assert.deepEqual(unexpected,[]); assert.deepEqual(browserErrors,[]);
  });
});
