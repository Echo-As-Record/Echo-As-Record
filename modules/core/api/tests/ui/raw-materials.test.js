'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {allows, checkedPage, stateText} = require('../../../../client_support/raw_materials/web/raw-materials.js');

const receipt = {id:'d2bece17-f3c1-475b-a3a3-c8420c549a41', kind:'recording_audio', media_type:'audio/wav',
  captured_at:'2026-01-01T00:00:00.123456Z', ended_at:null, size:1024, state:'accepted'};

test('raw materials allow only the authenticated GET shape, never arbitrary query data or identifiers', () => {
  const endpoint = '/v1/raw-materials';
  for (const suffix of ['', '?before=1', '?before=9007199254740991']) assert.ok(allows('GET',endpoint + suffix));
  for (const method of ['POST','PUT','DELETE','HEAD']) assert.equal(allows(method,endpoint),false);
  for (const suffix of ['/', '/receipt', '?', '?account=other', '?before=1&before=2', '?before=1&account=other',
    '?before=0','?before=-1','?before=1.5','?before=01','?before=9007199254740992','?before=1#x','?before=%31']) {
    assert.equal(allows('GET',endpoint + suffix),false);
  }
  assert.equal(allows('GET','https://example.invalid'+endpoint),false);
});

test('a malformed or non-progressing page cannot partially advance the receipt list', () => {
  const seen = new Set(['prior']);
  const page = {items:[receipt],next_before:12};
  assert.equal(checkedPage(page,null,seen),12);
  assert.equal(checkedPage({items:[],next_before:null},12,seen),null);
  for (const next_before of [0,-1,1.1,'11',12,13,undefined]) {
    assert.throws(() => checkedPage({...page,next_before},12,seen));
  }
  assert.throws(() => checkedPage({...page,items:[]},null,seen));
  for (const invalid of [{id:'prior'},{id:receipt.id},{id:1},{captured_at:'2026-02-30T00:00:00Z'},
    {ended_at:'unknown'}, {size:-1}, {size:1.5}, {media_type:'not a type'}, {state:'processed'}]) {
    assert.throws(() => checkedPage({...page,items:[receipt,{...receipt,id:'other',...invalid}]},null,seen));
  }
  assert.deepEqual([...seen],['prior']);
});

test('receipt states do not imply downstream processing or transcription', () => {
  assert.equal(stateText(receipt),'已接收 · 非转写结果');
  assert.equal(stateText({...receipt,state:'dispatched'}),'已分派');
  assert.equal(stateText({...receipt,kind:'recording_context',state:'dispatched'}),'已归档');
  assert.equal(stateText({...receipt,state:'rejected'}),'已拒绝');
});
