'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {allows,transport} = require('../../src/ear_api/static/results-user-modules.js');

const root = '/v1/user-modules', detail = root + '/generic_module';
const uuid4 = 'c1b468d0-1ece-4fc9-9bdb-0671185657ae';
const uuid7 = '0199f0a0-0000-7aaa-9bbb-000000000001';

test('personal module transport has a closed method/path matrix before auth or fetch', async () => {
  for (const path of [root,detail,detail+'/jobs',detail+'/jobs/'+uuid4,detail+'/jobs/'+uuid7]) {
    assert.equal(allows('GET',path),true);
  }
  assert.equal(allows('PUT',detail+'/settings'),true);
  assert.equal(allows('POST',detail+'/jobs'),true);
  let credentialsRead = 0, networkCalls = 0;
  const send = transport({AbortSignal,fetch() { networkCalls++; }},() => { credentialsRead++; },assert.fail);
  const scope = new AbortController().signal;
  for (const [method,path,body] of [
    ['GET','https://other.invalid'+root],['GET','//other.invalid'+root],['GET',root+'?account=b'],
    ['GET',root+'#b'],['GET',root+'\n'],['GET',root+'/../foo'],['GET',root+'/%61'],['GET',root+'/a%2fb'],
    ['GET',detail+'/jobs/'+uuid4.toUpperCase()],['GET',detail+'/settings'],['GET',root,'{}'],
    ['PUT',detail+'/settings'],['GET','/v1/settings/modules'],['POST',root,'{}'],['DELETE',detail],
    ['POST',detail+'/jobs/'+uuid4,'{}'],['PUT',detail+'/jobs','{}'],['GET','/v1/session']
  ]) await assert.rejects(send(scope,method,path,body),/Unexpected personal module request/);
  assert.equal(credentialsRead,0); assert.equal(networkCalls,0);
});

test('cancellation invalidates late 401 and success JSON after another account connects', async () => {
  for (const kind of ['late-fetch-401','late-json']) {
    const a = new AbortController(), b = new AbortController();
    let token = 'A'.repeat(43), ended = 0, release, reached;
    const entering = new Promise(resolve => { reached = resolve; });
    const fetch = async (url,options) => {
      assert.equal(url,detail);
      assert.deepEqual(Object.fromEntries(['method','mode','redirect','credentials','cache','referrerPolicy','body']
        .map(key => [key,options[key]])),{
        method:'GET',mode:'same-origin',redirect:'error',credentials:'omit',cache:'no-store',
        referrerPolicy:'no-referrer',body:undefined
      });
      assert.equal(options.headers.Accept,'application/json');
      if (options.headers.Authorization === 'Bearer ' + 'B'.repeat(43)) {
        return {ok:true,status:200,json:async () => ({name:'B'})};
      }
      assert.equal(options.headers.Authorization,'Bearer ' + 'A'.repeat(43));
      const held = () => new Promise(resolve => {
        release = value => { assert.ok(options.signal.aborted); resolve(value); }; reached();
      });
      return kind === 'late-fetch-401' ? held() : {ok:true,status:200,json:held};
    };
    const send = transport({AbortSignal,fetch},() => token,() => ended++);
    const request = send(a.signal,'GET',detail);
    await entering;
    a.abort(); token = 'B'.repeat(43);
    assert.deepEqual(await send(b.signal,'GET',detail),{name:'B'});
    release(kind === 'late-fetch-401' ? {ok:false,status:401} : {name:'A only'});
    await assert.rejects(request,{name:'AbortError'});
    assert.equal(ended,0);
  }
});
