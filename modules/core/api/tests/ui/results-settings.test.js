'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const settings = require('../../src/ear_api/static/results-settings.js');

const modules = '/v1/settings/module-controls', path = modules + '/recording_upload';
const modelPath = '/v1/settings/account-model', base = 'https://provider.example/v1';
const tokenA = 'A'.repeat(43), tokenB = 'B'.repeat(43);
const flush = () => new Promise(resolve => setImmediate(resolve));
const json = (body, status = 200) => ({ok:status >= 200 && status < 300, status, json:async () => body});

function harness(item, handle, {admin = true, managedWorker = false, fallback = false} = {}) {
  let token = tokenA;
  const calls = [];
  const doc = {};
  const make = tag => ({tag, children:[], dataset:{}, value:'', attrs:new Map(), listeners:{},
    get childElementCount() { return this.children.length; },
    append(...children) { this.children.push(...children); for (const child of children) child.parent = this; },
    replaceChildren(...children) { this.children = []; this.append(...children); },
    remove() { if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this); },
    replaceWith(next) { const parent = this.parent; parent.children[parent.children.indexOf(this)] = next; next.parent = parent; },
    contains(node) { return node === this || this.children.some(child => child.contains(node)); },
    find(match) { return this.children.flatMap(child => [...(match(child) ? [child] : []), ...child.find(match)]); },
    querySelectorAll(selector) {
      if (selector === 'button, input, select, textarea') return this.find(e => selector.split(', ').includes(e.tag));
      throw Error('Unexpected selector: ' + selector);
    },
    querySelector(selector) { return this.find(e => e.tag === selector)[0]; },
    setAttribute(key, value) { this.attrs.set(key, value); },
    removeAttribute(key) { this.attrs.delete(key); },
    addEventListener(event, fn) { this.listeners[event] = fn; },
    fire(event, submitter) { this.listeners[event]?.({preventDefault() {}, submitter}); },
    focus() { doc.activeElement = this; },
    get valueAsNumber() { return this.value === '' ? NaN : Number(this.value); }
  });
  const ids = ['results-settings-nav','results-settings-nav-status','results-settings-empty','results-list-head','week-pages',
    'results-list-footer','results-feed','results-settings-menu','results-settings-content','reader','source-filters',
    'results-account-model', ...['form','base','name','key','replace','refresh','status','clear-saved','clear','save',
      'replace-label','key-fields','summary','key-help','public-base','base-options','approved-fields','public-fields'].map(key => 'account-model-' + key)];
  const nodes = Object.fromEntries(ids.map(id => [id,make('div')]));
  const panel = make('article'); panel.dataset.settingId = item;
  const alternative = make('article'); alternative.dataset.settingId = 'preprocessing-modules';
  const account = make('article'); account.dataset.settingId = 'account';
  if (item === 'my-devices') {
    for (const id of ['account-settings-link','my-devices-link','my-devices-add','my-devices-type','my-devices-refresh',
      'my-devices-status','my-devices-list','my-devices-invitation','my-devices-code','my-devices-qr']) nodes[id] = make('div');
    nodes['my-devices-link'].parentElement = make('li');
    nodes['my-devices-qr'].getContext = () => ({fillRect() {}});
  }
  if (item === 'device-exchange') {
    for (const id of ['account-settings-link','device-exchange-link', ...['form','mode','url','port','pairing','action','key','status',
      'origin','public','warning','content','fields','token-status','key-field','relay-fields','effective','check','report','apply','save-apply','apply-help','refresh','advanced','lifecycle','lifecycle-status','enable','disable','restart'].map(key=>'exchange-'+key)]) nodes[id] = make('div');
    nodes['device-exchange-link'].parentElement = make('li');
  }
  if (item === 'model-policy') {
    nodes['account-settings-link'] = make('a');
    for (const key of ['link','form','mode','bases','addresses','help','status','refresh']) nodes['model-policy-'+key] = make('div');
    nodes['model-policy-link'].parentElement = make('li');
  }
  const adminSetting = ['device-exchange','model-policy'].includes(item);
  const managed = adminSetting || item === 'my-devices';
  Object.assign(doc,{getElementById:id => nodes[id], querySelectorAll:() => managed ? [panel,account] : fallback ? [alternative,panel] : [panel], createElement:make});
  const win = {document:doc, confirm:() => true, setTimeout, clearTimeout, fetch:async (url, init) => {
    calls.push({url,init,body:init.body === undefined ? undefined : JSON.parse(init.body)});
    assert.equal(init.mode, 'same-origin'); assert.equal(init.redirect, 'error');
    assert.equal(init.credentials, 'omit'); assert.equal(init.cache, 'no-store'); assert.equal(init.referrerPolicy, 'no-referrer');
    assert.equal(init.headers.Authorization, 'Bearer ' + token);
    if (url === '/v1/settings/navigation') return json({groups:[{id:'core',label:'Core',items:[...(fallback ? [{id:'preprocessing-modules',label:'Fallback'}] : []),{id:item,label:'Setting'}]}]});
    if (url === '/v1/admin/device-exchange/module' && !managedWorker) return json({},404);
    return handle(calls.at(-1), token);
  }};
  const controller = settings(win, assert.fail, undefined, {account:{show() {}}}, () => adminSetting ? null : token,
    {getToken:() => admin && adminSetting ? token : null});
  const show = (selection = item) => controller.show(selection, '', {formal:true,token,accountModuleControls:true,accountModelSettings:true,
    account:managed, managed, managedAdmin:adminSetting && admin});
  return {panel,nodes,win,calls,show,controller,changeToken(next) { controller.reset(); token = next; show(); }};
}

const summary = {id:'recording_upload',name:'Recording',description:'Fixture',category:'preprocessing',
  ready:false,readiness:'runtime_not_ready',enabled:false,effective_enabled:false,revision:1,has_fields:true};
const spec = (type, value, extra = {}) => ({type,label:type,description:type,default:value,apply:'live',...extra});
const fields = {flag:spec('boolean',false), count:spec('integer',2,{min:0,max:8}), ratio:spec('number',0.5,{min:0,max:1}),
  text:spec('string','',{max_length:1}), device:spec('string','cpu',{choices:['cpu','cuda'],apply:'restart'})};
const values = Object.fromEntries(Object.entries(fields).map(([key, field]) => [key,field.default]));
const detail = {scope:'account',...summary,revision:4,fields,values,apply_status:'host_not_wired',effective_revision:null,restart_required:true};

test('instance suspension is distinct from an account switch or a missing dependency', async () => {
  const row = {...summary, site_disabled:true, enabled:true, has_fields:false, readiness:'dependency_unavailable'};
  const ui = harness('preprocessing-modules', ({url}) => {
    assert.equal(url, modules);
    return json({scope:'account', modules:[row]});
  });
  ui.show(); await flush();
  const state = ui.panel.find(e => e.tag === 'dd').map(e => e.textContent).join(' ');
  assert.match(state, /等待管理员在服务器启用/);
  assert.doesNotMatch(state, /依赖不可用/);
});

test('scoped parameters use detail CAS and reject invalid values without sending a write', async () => {
  let written;
  const ui = harness('preprocessing-modules', ({url,init,body}) => {
    if (url === modules) return json({scope:'account',modules:[summary]});
    assert.equal(url,path);
    if (init.method === 'GET') return json(detail);
    written = body;
    return json({...detail,revision:5,values:body.values});
  });
  ui.show(); await flush();
  const form = () => ui.panel.find(e => e.tag === 'form')[0];
  const field = key => form().find(e => e.dataset.policyField === key)[0];
  assert.equal(field('device').tag,'select');
  for (const [key,invalid] of [['count',''],['count','1.5'],['count','9'],['ratio','Infinity'],['ratio','1.01'],
      ['text','ab'],['text','\uD800'],['device','invalid']]) {
    const control = field(key), previous = control.value;
    control.value = invalid; form().fire('submit');
    assert.equal(written,undefined,key); assert.equal(ui.win.document.activeElement,control);
    control.value = previous;
  }
  field('count').value = '8'; field('ratio').value = '0.25'; field('text').value = '🎧'; field('flag').checked = true;
  form().fire('submit'); await flush();
  assert.deepEqual(written,{enabled:false,expected_revision:4,values:{flag:true,count:8,ratio:0.25,text:'🎧',device:'cpu'}});
  assert.equal(field('ratio').value,0.25);
});

test('a wrong-scope detail never renders parameters or allows writes', async () => {
  const ui = harness('preprocessing-modules', ({url,init}) => {
    assert.equal(init.method,'GET');
    return url === modules ? json({scope:'account',modules:[summary]}) : json({...detail,scope:'global'});
  });
  ui.show(); await flush();
  assert.deepEqual(ui.panel.find(e => e.dataset.policyModule),[]);
  assert.match(ui.panel.find(e => e.attrs.get('role') === 'status')[0].textContent,/暂时无法读取/);
});

test('confirmed clearing uses an exact PUT; a late clear response cannot affect the next session', async () => {
  let release, signal, confirmed = false;
  const ui = harness('model-gateway', ({url,init,body}, token) => {
    assert.equal(url,modelPath);
    if (init.method === 'GET') return json({revision:7,configured:true,base_url:base,model:token === tokenA ? 'first' : 'second',
      has_api_key:true,approved_base_urls:[base]});
    assert.equal(init.headers['Content-Type'],'application/json');
    assert.deepEqual(body,{clear:true,expected_revision:7});
    signal = init.signal;
    return {ok:true,json:() => new Promise(resolve => { release = resolve; })};
  });
  ui.win.confirm = () => confirmed;
  ui.show(); await flush();
  const node = id => ui.nodes['account-model-' + id];
  assert.equal(node('clear-saved').hidden,false);
  node('clear-saved').fire('click');
  assert.equal(ui.calls.filter(call => call.init.method === 'PUT').length,0);
  confirmed = true; node('key').value = 'fake-unsubmitted'; node('clear-saved').fire('click'); await flush();
  assert.equal(node('key').value,''); assert.equal(typeof release,'function');
  ui.changeToken(tokenB); await flush();
  assert.equal(signal.aborted,true);
  release({revision:8,configured:false,base_url:null,model:null,has_api_key:false,approved_base_urls:[base]});
  await flush();
  assert.equal(node('name').value,'second'); assert.equal(node('clear-saved').hidden,false);
  assert.equal(ui.calls.filter(call => call.init.method === 'PUT').length,1);
});

test('account model custom URL needs an explicit grant, and changing the destination clears the draft key', async () => {
  const prior = 'https://one.example.com/v1', next = 'https://two.example.com/v1';
  const profile = {revision:3, configured:true, base_url:prior, model:'mine', has_api_key:true,
    approved_base_urls:[], allow_public_https:true};
  const writes = [];
  const ui = harness('model-gateway', ({url,init,body}) => {
    assert.equal(url,modelPath);
    if (init.method === 'GET') return json(profile);
    writes.push(body); return json({...profile,revision:4,base_url:body.base_url});
  });
  const n = id => ui.nodes['account-model-'+id];
  ui.show(); await flush();
  assert.equal(n('public-fields').hidden,false); assert.equal(n('base').disabled,true);
  assert.equal(n('public-base').value,prior); assert.equal(n('key').required,false);
  n('replace').checked = true; n('replace').fire('change'); n('key').value = 'draft-for-first';
  n('public-base').value = next; n('public-base').fire('input');
  assert.equal(n('key').value,''); assert.equal(n('key').required,true);
  n('form').fire('submit'); assert.deepEqual(writes,[]);
  n('key').value = 'draft-for-second'; n('form').fire('submit'); await flush();
  assert.deepEqual(writes,[{expected_revision:3,base_url:next,model:'mine',api_key:'draft-for-second'}]);
  assert.equal(n('key').value,''); assert.equal(n('key').required,false);
  Object.assign(profile,{allow_public_https:false,configured:false,base_url:null,model:null});
  n('refresh').fire('click'); await flush(); assert.equal(n('public-fields').hidden,true);
  assert.equal(n('save').disabled,true); assert.equal(n('clear-saved').disabled,false);
  n('form').fire('submit'); assert.equal(writes.length,1); assert.match(n('summary').textContent,/关闭模型出口/);
});

const policyPath = '/v1/settings/model-policy';
const offline = {revision:'a'.repeat(64), approved_base_urls:[], allow_public_https:false};
const policyNodes = ui => key => ui.nodes['model-policy-'+key];

test('site model policy ignores advertised personal links, missing support and malformed replies', async () => {
  const ordinary = harness('model-policy', assert.fail, {admin:false});
  ordinary.show(); await flush();
  assert.ok(ordinary.panel.hidden && policyNodes(ordinary)('link').parentElement.hidden);
  assert.ok(!ordinary.calls.some(call => call.url === policyPath));
  for (const [data,code] of [[{},404],[{...offline,revision:'A'.repeat(64)},200],[{...offline,revision:'a'.repeat(63)},200],
    [{...offline,allow_public_https:1},200],[{...offline,approved_base_urls:[base,base]},200],
    [{...offline,approved_base_urls:['http://provider.example']},200],[{...offline,extra:'unexpected'},200]]) {
    const ui = harness('model-policy', () => json(data,code)), n = policyNodes(ui);
    ui.show(); await flush();
    assert.equal(n('form').hidden,true);
    assert.match(n('status').textContent,code === 404 ? /不支持/ : /无法读取/);
    n('form').fire('submit'); assert.ok(!ui.calls.some(call => call.init.method === 'PUT'));
  }
});

test('site policy validates exact URLs and list limits, preserves public exceptions, confirms clearing', async () => {
  let policy = offline, confirmed = false, sequence = 0;
  const ui = harness('model-policy', ({url,init,body}) => {
    assert.equal(url,policyPath);
    if (init.method === 'PUT') {
      assert.equal(body.expected_revision,policy.revision);
      policy = {revision:String(++sequence).repeat(64),approved_base_urls:body.approved_base_urls,allow_public_https:body.allow_public_https};
    }
    return json(policy);
  });
  const n = policyNodes(ui), save = () => n('form').fire('submit');
  const writes = () => ui.calls.filter(call => call.init.method === 'PUT').map(call => call.body);
  const change = mode => { n('mode').value = mode; n('mode').fire('change'); };
  ui.show(); await flush(); assert.equal(n('mode').value,'off'); assert.ok(n('bases').disabled);
  const list = Array.from({length:32},(_,i) => `https://service-${i}.example:8443/v1`);
  change('list');
  for (const bad of ['', base+'\n'+base, [...list,base].join('\n'), 'http://a.example','https://A.example',
    'https://user@a.example',base+'/',base+'?x=1',base+'#x',base+'/../x','https://a.example:443','https://a.example:65536']) {
    n('bases').value = bad; save(); assert.equal(ui.win.document.activeElement,n('bases')); assert.deepEqual(writes(),[]);
  }
  n('bases').value = list.join('\n'); save(); await flush();
  assert.deepEqual(writes(),[{expected_revision:offline.revision,approved_base_urls:list,allow_public_https:false}]);
  change('public'); save(); await flush();
  assert.deepEqual(writes()[1],{expected_revision:'1'.repeat(64),approved_base_urls:list,allow_public_https:true});
  assert.equal(n('mode').value,'public'); assert.equal(n('bases').value,list.join('\n'));
  ui.win.confirm = text => { assert.match(text,/清空/); return confirmed; };
  change('off'); save(); assert.equal(writes().length,2); assert.equal(n('bases').value,list.join('\n'));
  confirmed = true; save(); await flush();
  assert.deepEqual(writes()[2],{expected_revision:'2'.repeat(64),approved_base_urls:[],allow_public_https:false});
  assert.equal(n('bases').value,''); assert.match(n('status').textContent,/立即生效/);
});

test('public access with no explicit destinations requires opt-in and refresh reflects revocation', async () => {
  const ui = harness('model-policy', ({init}) => init.method === 'GET' ? json(offline)
    : json({...offline,revision:'b'.repeat(64),allow_public_https:true}));
  const n = policyNodes(ui);
  ui.show(); await flush();
  n('mode').value = 'public'; n('mode').fire('change');
  assert.match(n('status').textContent,/尚未保存/);
  n('form').fire('submit'); await flush();
  assert.deepEqual(ui.calls.filter(c => c.init.method === 'PUT').map(c => c.body),[
    {expected_revision:offline.revision,approved_base_urls:[],allow_public_https:true}
  ]);
  assert.equal(n('mode').value,'public'); assert.equal(n('bases').disabled,false);
  n('refresh').fire('click'); await flush();
  assert.equal(n('mode').value,'off'); assert.equal(n('bases').disabled,true);
});

test('policy conflict, uncertain write or mismatched receipt reloads once and never replays the write', async () => {
  for (const code of [409,503,200]) {
    let reads = 0;
    const ui = harness('model-policy', ({init}) => init.method === 'GET'
      ? json(++reads === 1 ? offline : {...offline,revision:'f'.repeat(64),approved_base_urls:[base]})
      : json(offline,code));
    const n = policyNodes(ui);
    ui.show(); await flush(); n('mode').value = 'public'; n('mode').fire('change'); n('form').fire('submit'); n('form').fire('submit'); await flush();
    assert.deepEqual(ui.calls.filter(call => call.url === policyPath).map(call => call.init.method),['GET','PUT','GET']);
    assert.equal(n('mode').value,'list'); assert.equal(n('bases').value,base);
    assert.match(n('status').textContent,code === 409 ? /未保存.*重新读取/ : /无法确认.*重新读取/);
  }
});

test('a late policy response cannot backfill a different session or cause an old-token refresh', async () => {
  let release, signal;
  const ui = harness('model-policy', ({init},token) => {
    if (init.method === 'GET') return json(token === tokenA ? offline : {...offline,approved_base_urls:[base]});
    signal = init.signal; return {ok:true,json:() => new Promise(resolve => { release = resolve; })};
  });
  const n = policyNodes(ui);
  ui.show(); await flush(); n('mode').value = 'public'; n('mode').fire('change'); n('form').fire('submit'); await flush();
  ui.changeToken(tokenB); await flush(); assert.ok(signal.aborted);
  release({...offline,allow_public_https:true}); await flush();
  assert.equal(n('mode').value,'list'); assert.equal(n('bases').value,base); assert.doesNotMatch(n('status').textContent,/已保存/);
  assert.equal(ui.calls.filter(c => c.url === policyPath).length,3);
  ui.controller.hide(); assert.equal(n('bases').value,''); assert.equal(n('form').hidden,true);
});

test('device invitations are shown only in the logged-in panel and cleared when leaving', async () => {
  const invite = 'ear-device-pair:?origin=https%3A%2F%2Fear.example.test&token=synthetic';
  const ui = harness('my-devices', ({url,init}) => {
    if (url === '/v1/devices') return json({devices:[{device_id:'test-a', name:'Mobile'}]});
    if (url === '/v1/devices/invitations') {
      assert.equal(init.method,'POST');
      return json({link:invite,qr:['01','10'],expires_at:Date.now()/1000 + 300},201);
    }
    assert.equal(url,'/v1/devices/test-a');
    assert.equal(init.method,'DELETE');
    return json({revoked:true});
  });
  ui.show(); await flush();
  const node = id => ui.nodes['my-devices-' + id];
  assert.equal(node('add').disabled,false);
  node('add').fire('click'); await flush();
  assert.equal(node('code').value,invite);
  assert.equal(node('qr').hidden,false);
  node('type').value = 'desktop'; node('type').fire('change');
  assert.equal(node('code').value,'');
  node('add').fire('click'); await flush();
  assert.deepEqual(ui.calls.filter(c => c.url === '/v1/devices/invitations').map(c => c.body), [{},{device_type:'desktop'}]);
  node('list').find(e => e.tag === 'button')[0].fire('click'); await flush();
  assert.equal(node('list').childElementCount,0);
  ui.controller.hide();
  assert.equal(node('code').value,'');
  assert.equal(node('qr').hidden,true);
  assert.ok(ui.calls.every(call => !call.url.includes('token=')));
});

const exchangePath = '/v1/admin/device-exchange/settings', checkPath = '/v1/admin/device-exchange/check';
const origin = 'https://ear.example.test';
const exchange = {origin,public_origin:origin,revision:0,allow_new_pairing:true,restart_required:false,
  relay:{url:'https://relay.example.test',quic_port:null,token_configured:true},
  effective_relay:{url:'https://relay.example.test',quic_port:null,token_configured:true}};
const controls = ui => name => ui.nodes['exchange-'+name];

test('personal accounts cannot open the administrator device panel, even via deep link and advertised navigation', async () => {
  const ui = harness('device-exchange', assert.fail, {admin:false});
  ui.show(); await flush();
  assert.equal(ui.panel.hidden,true); assert.equal(ui.nodes['device-exchange-link'].parentElement.hidden,true);
  assert.ok(!ui.calls.some(call => call.url.startsWith('/v1/admin/')));
});

test('exchange admin scopes CAS writes, validates new targets and never forwards a stored token to a changed route', async () => {
  let current = exchange;
  const ui = harness('device-exchange', ({url,init,body}) => {
    assert.equal(url,exchangePath);
    if (init.method === 'GET') return json(current);
    assert.equal(init.method,'PUT'); assert.equal(init.headers['Content-Type'],'application/json');
    assert.equal(body.revision,current.revision);
    current = {...current,revision:current.revision+1,allow_new_pairing:body.allow_new_pairing ?? current.allow_new_pairing,
      ...(body.relay ? {relay:{url:body.relay.url,quic_port:body.relay.quic_port,token_configured:body.relay.token_action === 'replace'},restart_required:true} : {})};
    return json(current);
  });
  const n = controls(ui), save = () => n('form').fire('submit'), writes = () => ui.calls.filter(c=>c.init.method === 'PUT').map(c=>c.body);
  ui.show(); await flush();
  assert.equal(n('key').value,''); assert.equal(n('warning').hidden,true);
  assert.equal(n('save-apply').hidden,true); // legacy sidecar cannot be restarted by the Web host
  n('pairing').checked = false; save(); await flush();
  assert.deepEqual(writes(),[{revision:0,allow_new_pairing:false}]);
  for (const url of ['https://user:pass@relay.example.test','https://relay.example.test/path','http://relay.example.test','https://relay.example.test?key=bad']) {
    n('url').value = url; save(); assert.equal(writes().length,1);
  }
  n('url').value = current.relay.url; n('port').value = '65536'; save(); assert.equal(writes().length,1);
  n('port').value = '8080'; save(); assert.equal(writes().length,1); assert.match(n('status').textContent,/须.*替换/);
  n('action').value = 'replace'; n('action').fire('change'); n('key').value = 'not printable'; save(); assert.equal(writes().length,1);
  const secret = 'synthetic-credential'; n('key').value = secret; save(); await flush();
  assert.deepEqual(writes()[1],{revision:1,relay:{url:exchange.relay.url,quic_port:8080,token_action:'replace',token:secret}});
  assert.equal(n('key').value,''); assert.match(n('apply').textContent,/待重启/); assert.match(n('effective').textContent,/默认端口/);
  assert.ok(!ui.calls.some(c=>c.url.includes(secret)));
  n('mode').value = 'off'; n('mode').fire('change'); ui.win.confirm = () => false; save(); assert.equal(writes().length,2);
  ui.win.confirm = () => true; save(); await flush();
  assert.deepEqual(writes()[2],{revision:2,relay:{url:null,quic_port:null,token_action:'clear'}});
});

test('diagnostics check the running service without a draft target or secret; leaving clears pending credentials and late results', async () => {
  let reply, signal;
  const ui = harness('device-exchange', ({url,init,body}) => {
    if (url === exchangePath) return json({...exchange,public_origin:'https://other.example.test'});
    assert.equal(url,checkPath); assert.equal(init.method,'POST'); assert.deepEqual(body,{});
    signal = init.signal;
    return {ok:true,json:()=>new Promise(resolve=>{ reply = resolve; })};
  });
  const n = controls(ui); ui.show(); await flush(); assert.equal(n('warning').hidden,false);
  const diagnostics = {origin,public_origin:origin,relay:'tls_ok',admission:'unknown',service:'running',end_to_end:'not_tested'};
  n('check').fire('click'); await flush(); reply(diagnostics); await flush();
  assert.equal(n('warning').hidden,true); assert.match(n('report').children.map(el=>el.textContent).join(' '),/TLS.*未知.*未测试/);
  n('action').value = 'replace'; n('action').fire('change'); n('key').value = 'draft';
  n('url').value = 'https://unsaved.example.test'; n('check').fire('click'); await flush();
  ui.controller.hide(); assert.equal(n('key').value,''); assert.equal(n('url').value,''); assert.equal(signal.aborted,true);
  reply(diagnostics); await flush(); assert.deepEqual(n('report').children,[]); assert.equal(n('origin').textContent,'');
});

test('missing backend, stale revision and ambiguous saves require a reread and never auto-submit', async () => {
  let status = 404;
  const ui = harness('device-exchange', () => status ? json({code:'fixture_error'},status) : json(exchange));
  const n = controls(ui); ui.show(); await flush(); assert.equal(n('content').hidden,true); assert.match(n('status').textContent,/未接通/);
  for (const [error, message] of [[409,/修订已变化/],[503,/无法确认保存/]]) {
    status = 0; n('refresh').fire('click'); await flush();
    status = error; n('pairing').checked = false; n('form').fire('submit'); await flush();
    assert.equal(n('content').hidden,true); assert.match(n('status').textContent,message);
    const count = ui.calls.length; n('form').fire('submit'); await flush(); assert.equal(ui.calls.length,count);
  }
});


test('module enable and restart are revisioned host requests, not premature runtime success', async () => {
  let revision = 0, enabled = false, observed = null; const edits = [];
  const ui = harness('device-exchange', ({url,init,body}) => {
    if (url === exchangePath) { assert.equal(observed?.revision,revision); return json(exchange); }
    assert.equal(url,'/v1/admin/device-exchange/module');
    if (init.method === 'PUT') { assert.equal(body.revision,revision); edits.push(body.action); revision++; enabled = body.action !== 'disable'; }
    return json({revision,enabled,observed});
  }, {managedWorker:true});
  const n = controls(ui); ui.show(); await flush();
  assert.equal(n('enable').disabled,false); assert.equal(n('restart').disabled,true);
  n('enable').fire('click'); await flush(); assert.match(n('lifecycle-status').textContent,/等待宿主/);
  assert.ok(!ui.calls.some(c => c.url === exchangePath)); observed = {revision,enabled};
  n('refresh').fire('click'); await flush(); assert.equal(n('content').hidden,false);
  ui.win.confirm = () => false; n('restart').fire('click'); assert.equal(revision,1);
  ui.win.confirm = () => true; n('restart').fire('click'); await flush(); assert.equal(n('content').hidden,true);
  n('disable').fire('click'); await flush(); assert.deepEqual(edits,['enable','restart','disable']);
  observed = {revision,enabled}; n('refresh').fire('click'); await flush(); assert.match(n('lifecycle-status').textContent,/确认模块停用/);
  ui.controller.hide(); assert.equal(n('enable').disabled,true); assert.equal(n('lifecycle').hidden,true);
});


const hostPath = '/v1/admin/device-exchange/module';
const started = revision => ({revision,enabled:true,observed:{revision,enabled:true}});
const writes = ui => ui.calls.filter(c => c.init.method === 'PUT').map(c => [c.url,c.body]);

test('save and apply waits for a matching host receipt and live settings without replaying writes', async () => {
  let state = started(4), current = exchange, reads = 0;
  const ui = harness('device-exchange', ({url,body}) => {
    if (url === hostPath) {
      if (body) { state = {...state,revision:5}; return json(state); }
      if (state.revision === 5) state = started(5);
      return json(state);
    }
    assert.equal(url,exchangePath);
    if (body) current = {...current,revision:1,restart_required:true,
      relay:{...exchange.relay,quic_port:7812,token_configured:false}};
    if (state.observed.revision === 5) {
      if (++reads === 1) return json({},503);
      current = {...current,restart_required:false,effective_relay:current.relay};
    }
    return json(current);
  }, {managedWorker:true});
  const n = controls(ui), apply = () => n('form').fire('submit', n('save-apply'));
  ui.show(); await flush(); assert.equal(n('save-apply').hidden,false);
  n('port').value='7812'; n('action').value='clear';
  ui.win.confirm=()=>false; apply(); assert.deepEqual(writes(ui),[]);
  ui.win.confirm=()=>true; apply(); apply(); await flush();
  assert.match(n('status').textContent,/等待模块/); assert.equal(n('refresh').disabled,true);
  for (let i=0;i<60 && n('refresh').disabled;i++) await new Promise(resolve=>setTimeout(resolve,50));
  assert.match(n('status').textContent,/已保存并应用/); assert.match(n('effective').textContent,/7812/);
  assert.deepEqual(writes(ui),[
    [exchangePath,{revision:0,relay:{url:exchange.relay.url,quic_port:7812,token_action:'clear'}}],
    [hostPath,{revision:4,action:'restart'}]
  ]);
  assert.equal(reads,2); assert.equal(n('restart').disabled,false);
});

test('live pairing policy applies without interrupting connections', async () => {
  const ui = harness('device-exchange', ({url,body}) => url === hostPath ? json(started(1))
    : json(body ? {...exchange,revision:1,allow_new_pairing:false} : exchange),{managedWorker:true});
  const n=controls(ui); ui.show(); await flush(); ui.win.confirm=assert.fail;
  n('pairing').checked=false; n('form').fire('submit',n('save-apply')); await flush();
  assert.match(n('status').textContent,/无需重启/);
  assert.deepEqual(writes(ui),[[exchangePath,{revision:0,allow_new_pairing:false}]]);
});

for (const scenario of ['host conflict','restart unknown','changed settings','stale settings','different runtime']) {
  test('apply already saved changes without rewriting them: '+scenario, async () => {
    let requested = false;
    const ui = harness('device-exchange', ({url,body}) => {
      if (url === exchangePath) return json({...exchange,revision:requested && scenario==='changed settings'?2:1,
        restart_required:!requested || scenario==='stale settings',
        effective_relay:scenario==='different runtime'?{...exchange.relay,quic_port:1234}:exchange.relay});
      if (!body) return json(started(3));
      requested=true;
      if (scenario==='restart unknown') return json({},503);
      return json(started(scenario==='host conflict'?5:4));
    }, {managedWorker:true});
    const n=controls(ui); ui.show(); await flush();
    n('form').fire('submit',n('save-apply')); await flush();
    assert.deepEqual(writes(ui),[[hostPath,{revision:3,action:'restart'}]]);
    assert.match(n('status').textContent,/设置已保存.*重新读取/);
    assert.equal(n('refresh').disabled,false); assert.equal(n('content').hidden,true);
  });
}

test('leaving during the save must not initiate a late restart', async () => {
  let finish;
  const ui = harness('device-exchange', ({url,body}) => {
    if (url === hostPath) return json(started(0));
    if (!body) return json(exchange);
    return {ok:true,json:()=>new Promise(resolve=>{finish=resolve;})};
  }, {managedWorker:true});
  const n=controls(ui); ui.show(); await flush(); n('mode').value='off';
  n('form').fire('submit',n('save-apply')); await flush(); ui.controller.hide();
  finish({...exchange,revision:1,restart_required:true}); await flush();
  assert.equal(writes(ui).length,1); assert.equal(n('status').textContent,'');
});


test('the old extraction bookmark selects application management', async () => {
  const ui = harness('application-modules', ({url}) => {
    assert.equal(url,modules);
    return json({scope:'account',modules:[]});
  }, {fallback:true});
  ui.show('extraction-modules');
  await flush();
  assert.equal(ui.panel.hidden,false);
});

test('Activities & Notes settings submit only the saved interval after explicit confirmation', async () => {
  const interval={start:'2026-01-01T00:00:00.000001Z',end:'2026-01-02T00:00:00.000001Z'};
  const row={...summary,id:'activity',category:'extraction',enabled:true,effective_enabled:true};
  const task={...detail,...row,manual_extract_max_seconds:86400,manual_task:{kind:'extract',global_revision:1,interval}};
  const fid='0199f0a0-0009-7aaa-9bbb-000000000001', submit=modules+'/activity/actions/submit';
  const writes=[];
  const ui=harness('application-modules', ({url,init,body})=>{
    if (url===modules) return json({scope:'account',modules:[row]});
    if (url===modules+'/activity') return json(task);
    if (url===submit) {
      assert.equal(init.method,'POST'); writes.push(body);
      return writes.length===1 ? json({},503) : json({status:'accepted',business_status:'pending',integration:'existing_command',feedback_id:fid,root_feedback_id:fid},202);
    }
    assert.equal(url,'/v1/feedback/'+fid+'/status');
    return json({feedback_id:fid,integration:'existing_command',completion_source:null,status:'pending'});
  });
  let accepted=false;
  ui.win.crypto=require('node:crypto').webcrypto;
  ui.win.confirm=text=>{assert.ok(text.includes(interval.start)&&text.includes(interval.end));return accepted;};
  ui.show(); await flush();
  const submitButton=ui.panel.find(e=>e.textContent==='按已保存区间提取')[0];
  assert.ok(submitButton); submitButton.fire('click'); await flush(); assert.equal(writes.length,0);
  accepted=true; submitButton.fire('click'); await flush(); await flush(); assert.equal(writes.length,1);
  assert.deepEqual(writes[0].interval,interval); assert.equal(writes[0].confirm,true);
  assert.ok(!ui.calls.some(c=>c.url==='/v1/feedback'));
  submitButton.fire('click'); await flush(); assert.deepEqual(writes[1],writes[0]);
  ui.panel.find(e=>e.textContent==='刷新提取状态')[0].fire('click'); await flush();
  assert.match(ui.panel.find(e=>e.textContent?.startsWith('提取状态：'))[0].textContent,/尚未确认完成/);
});


test('reloaded manual task restores the stored ticket; no background submit or new UUID', async () => {
  const interval={start:'2026-01-01T00:00:00Z',end:'2026-01-01T00:15:00Z'};
  const rid='0199f0a0-0009-7aaa-9bbb-000000000001', fid='0199f0a0-0009-7aaa-9bbb-000000000002';
  const row={...summary,id:'activity',category:'extraction',enabled:true,effective_enabled:true};
  const state={kind:'extract',interval,global_revision:1,request_id:rid};
  for (const confirmed of [false,true]) {
    const recovered={...state,...(confirmed?{feedback_id:fid}:{})};
    const ui=harness('application-modules',({url,init,body})=>{
      if(url===modules) return json({scope:'account',modules:[row]});
      if(url===modules+'/activity') return json({...detail,...row,manual_task:recovered});
      if(url===modules+'/activity/actions/submit') {
        assert.equal(confirmed,false);assert.equal(init.method,'POST');assert.equal(body.request_id,rid);
        return json({status:'accepted',business_status:'pending',integration:'existing_command',feedback_id:fid,root_feedback_id:fid},202);
      }
      assert.equal(url,'/v1/feedback/'+fid+'/status');return json({feedback_id:fid,integration:'existing_command',completion_source:null,status:'pending'});
    });
    // No cryptographic UUID generator provided: recovery must not mint a new ID.
    ui.show();await flush();assert.equal(ui.calls.some(call=>call.init.method==='POST'),false);
    if(!confirmed){ui.panel.find(e=>e.textContent==='手动核对并恢复原请求')[0].fire('click');await flush();}
    ui.panel.find(e=>e.textContent==='刷新提取状态')[0].fire('click');await flush();
    assert.equal(ui.calls.filter(call=>call.init.method==='POST').length,confirmed?0:1);
  }
});


test('wide authorization scope allows saving and enforces per-job sub-window limits', async () => {
  for (const [seconds,badEnd,goodEnd] of [
    [86400,'2026-01-02T00:00:00.000002Z','2026-01-02T00:00:00.000001Z'],
    [undefined,'2026-01-01T00:15:00.000002Z','2026-01-01T00:15:00.000001Z'],
  ]) {
    const scopeStart='1970-01-01T00:00:00Z', scopeEnd='2099-12-31T23:59:59Z';
    const subStart='2026-01-01T00:00:00.000001Z';
    const fid='0199f0a0-0009-7aaa-9bbb-000000000009';
    const row={...summary,id:'activity',category:'extraction',enabled:true,effective_enabled:true};
    const task={...detail,...row,restart_required:false,
      fields:{window_start:spec('string',scopeStart),window_end:spec('string',scopeEnd),allow_model_calls:spec('boolean',false)},
      values:{allow_model_calls:true,window_start:scopeStart,window_end:scopeEnd},
      ...(seconds===undefined?{}:{manual_extract_max_seconds:seconds}),
      manual_task:{kind:'extract',global_revision:1,interval:{start:scopeStart,end:scopeEnd}}};
    const writes=[];
    const ui=harness('application-modules',({url,init,body})=>{
      if(url===modules) return json({scope:'account',modules:[row]});
      if(url===modules+'/activity' && init.method==='GET') return json(task);
      if(url===modules+'/activity' && init.method==='PUT') {
        writes.push({kind:'put',body});
        return json({...task,revision:task.revision+1,values:body.values});
      }
      assert.equal(url,modules+'/activity/actions/submit');
      writes.push({kind:'submit',body});
      return json({status:'accepted',business_status:'pending',integration:'existing_command',feedback_id:fid,root_feedback_id:fid},202);
    });
    ui.win.crypto=require('node:crypto').webcrypto;
    ui.win.confirm=()=>true;
    ui.show();await flush();
    assert.equal(ui.panel.find(e=>e.textContent==='按已保存区间提取').length,0);
    const subSubmit=ui.panel.find(e=>e.textContent==='按所选子区间提取')[0];
    assert.ok(subSubmit);
    // Reversed authorization bounds in settings form are rejected without a PUT.
    const endField=ui.panel.find(e=>e.dataset.policyField==='window_end')[0];
    endField.value='1969-12-31T23:59:59Z';
    ui.panel.find(e=>e.tag==='form')[0].fire('submit');await flush();
    assert.equal(writes.length,0);
    assert.equal(ui.win.document.activeElement.dataset.policyField,'window_end');
    // Over-limit sub-window (even by 1 microsecond) is rejected without POSTing.
    const startSub=ui.panel.find(e=>e.dataset.extractField==='start')[0];
    const endSub=ui.panel.find(e=>e.dataset.extractField==='end')[0];
    startSub.value=subStart; endSub.value=badEnd;
    subSubmit.fire('click');await flush();
    assert.equal(writes.length,0);
    assert.equal(ui.win.document.activeElement.dataset.extractField,'end');
    // Valid <=limit sub-window inside wide scope submits cleanly.
    endSub.value=goodEnd;
    subSubmit.fire('click');await flush();await flush();
    assert.equal(writes.length,1);
    assert.equal(writes[0].kind,'submit');
    assert.deepEqual(writes[0].body.interval,{start:subStart,end:goodEnd});
  }
});

test('MOSS device picker distinguishes bundle preference, explicit Ascend, and CPU', async () => {
  const choices = ['cpu','cuda','npu'];
  const row = {...detail,fields:{moss_device:spec('string','cuda',{choices,apply:'restart'})},values:{moss_device:'cuda'}};
  const ui = harness('preprocessing-modules', ({url,init,body}) => {
    if (url === modules) return json({scope:'account',modules:[summary]});
    if (init.method === 'GET') return json(row);
    assert.equal(body.values.moss_device,'npu');
    return json({...row,revision:5,values:body.values});
  });
  ui.show(); await flush();
  const picker = () => ui.panel.find(e => e.dataset.policyField === 'moss_device')[0];
  assert.equal(picker().value,'cuda');
  assert.deepEqual(picker().children.map(x=>x.value),choices);
  assert.match(picker().children[1].textContent,/加速器/);
  assert.match(picker().children[2].textContent,/昇腾 NPU/);
  picker().value='npu'; ui.panel.find(e => e.tag === 'form')[0].fire('submit'); await flush();
  assert.equal(picker().value,'npu');
});
