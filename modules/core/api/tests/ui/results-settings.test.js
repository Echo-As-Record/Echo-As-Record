'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const settings = require('../../src/ear_api/static/results-settings.js');

const modules = '/v1/settings/module-controls', path = modules + '/recording_upload';
const modelPath = '/v1/settings/account-model', base = 'https://provider.example/v1';
const tokenA = 'A'.repeat(43), tokenB = 'B'.repeat(43);
const flush = () => new Promise(resolve => setImmediate(resolve));
const json = (body, status = 200) => ({ok:status >= 200 && status < 300, status, json:async () => body});

function harness(item, handle) {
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
    fire(event) { this.listeners[event]?.({preventDefault() {}}); },
    focus() { doc.activeElement = this; },
    get valueAsNumber() { return this.value === '' ? NaN : Number(this.value); }
  });
  const ids = ['results-settings-nav','results-settings-nav-status','results-settings-empty','results-list-head','week-pages',
    'results-list-footer','results-feed','results-settings-menu','results-settings-content','reader','source-filters',
    'results-account-model', ...['form','base','name','key','replace','refresh','status','clear-saved','clear','save',
      'replace-label','key-fields','summary','key-help'].map(key => 'account-model-' + key)];
  const nodes = Object.fromEntries(ids.map(id => [id,make('div')]));
  const panel = make('article'); panel.dataset.settingId = item;
  const account = make('article'); account.dataset.settingId = 'account';
  if (item === 'my-devices') {
    for (const id of ['account-settings-link','my-devices-link','my-devices-add','my-devices-refresh',
      'my-devices-status','my-devices-list','my-devices-invitation','my-devices-code','my-devices-qr']) nodes[id] = make('div');
    nodes['my-devices-link'].parentElement = make('li');
    nodes['my-devices-qr'].getContext = () => ({fillRect() {}});
  }
  Object.assign(doc,{getElementById:id => nodes[id], querySelectorAll:() => item === 'my-devices' ? [panel,account] : [panel], createElement:make});
  const win = {document:doc, confirm:() => true, setTimeout, clearTimeout, fetch:async (url, init) => {
    calls.push({url,init,body:init.body === undefined ? undefined : JSON.parse(init.body)});
    assert.equal(init.mode, 'same-origin'); assert.equal(init.redirect, 'error');
    assert.equal(init.credentials, 'omit'); assert.equal(init.cache, 'no-store'); assert.equal(init.referrerPolicy, 'no-referrer');
    assert.equal(init.headers.Authorization, 'Bearer ' + token);
    if (url === '/v1/settings/navigation') return json({groups:[{id:'core',label:'Core',items:[{id:item,label:'Setting'}]}]});
    return handle(calls.at(-1), token);
  }};
  const controller = settings(win, assert.fail, undefined, {account:{show() {}}}, () => token);
  const show = () => controller.show(item, '', {formal:true,token,accountModuleControls:true,accountModelSettings:true,
    account:item === 'my-devices', managed:item === 'my-devices'});
  return {panel,nodes,win,calls,show,controller,changeToken(next) { controller.reset(); token = next; show(); }};
}

const summary = {id:'recording_upload',name:'Recording',description:'Fixture',category:'preprocessing',
  ready:false,readiness:'runtime_not_ready',enabled:false,effective_enabled:false,revision:1,has_fields:true};
const spec = (type, value, extra = {}) => ({type,label:type,description:type,default:value,apply:'live',...extra});
const fields = {flag:spec('boolean',false), count:spec('integer',2,{min:0,max:8}), ratio:spec('number',0.5,{min:0,max:1}),
  text:spec('string','',{max_length:1}), device:spec('string','cpu',{choices:['cpu','cuda'],apply:'restart'})};
const values = Object.fromEntries(Object.entries(fields).map(([key, field]) => [key,field.default]));
const detail = {scope:'account',...summary,revision:4,fields,values,apply_status:'host_not_wired',effective_revision:null,restart_required:true};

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
  node('list').find(e => e.tag === 'button')[0].fire('click'); await flush();
  assert.equal(node('list').childElementCount,0);
  ui.controller.hide();
  assert.equal(node('code').value,'');
  assert.equal(node('qr').hidden,true);
  assert.ok(ui.calls.every(call => !call.url.includes('token=')));
});
