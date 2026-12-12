'use strict';

(() => {
  const ui = window.EarModuleUI, recording = window.EarRecording;
  const $ = (id) => document.getElementById(id);
  if (!ui || !recording) { $('status').textContent = '无法加载录音页面，请刷新后重试。'; return; }
  const {receipts, allows, hasPendingWork, processorSummary, audioState, audioUpload, recordingLane, readLane:parseLane,
    readReceipt, submit, uploadGuardError, showResult, resultError} = recording;
  const {isId:validJob} = ui;
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (typeof text === 'string') node.textContent = text;
    return node;
  };
  function button(text, fn) {
    const b = el('button',null,text); b.type = 'button'; b.addEventListener('click',fn); return b;
  }
  const tokenInput = $('token-input');
  const fileInput = $('audio-file');
  const jobInput = $('job-id');
  const status = (text) => { $('status').textContent = text; };
  const errors = new Map([
    [401, '令牌无效或授权已撤销。'], [403, '当前录音所有者授权或同源校验未通过。'],
    [404, '未找到任务，或此部署未启用录音上传。'],
    [409, '同一录音已用不同的开始时间接收，请核对录音时间。'],
    [413, '文件超过此部署的录音大小上限。'], [415, '只支持 WAV 或 M4A 文件。'],
    [422, '录音格式、任务编号或开始时间无效。'], [429, '已有上传正在接收，请稍后重试。']
  ]);
  let noAuth = false;
  let token = null;
  let pending = null;
  let timer = null;
  let enabled, processing;
  let recent = [];
  let readback;
  const results = $('recording-result');

  function controls() {
    $('upload-fields').disabled = pending !== null || enabled !== true;
    $('lookup-fields').disabled = $('refresh-lane').disabled = pending !== null;
  }

  function cancel() {
    clearTimeout(timer);
    timer = null;
    pending?.abort();
    readback?.abort(); readback = null;
    results.replaceChildren();
    pending = null;
    controls();
  }

  function disconnect(message) {
    cancel();
    token = null;
    enabled = processing = undefined;
    recent = [];
    controls();
    $('lane-status').textContent = '';
    $('recent-recordings').replaceChildren();
    tokenInput.value = '';
    $('upload-form').reset();
    $('lookup-form').reset();
    $('recordings').hidden = !noAuth;
    $('connect-form').hidden = noAuth;
    status(message);
  }

  const request = ui.scopedRequest(window,allows,() => {
    if (!noAuth && token === null) throw {status:401};
    return token;
  });
  const session = ui.scopedRequest(window,(method,path) => method === 'GET' && path === '/v1/session',() => null);

  async function readLane(controller) {
    let runtime;
    try {
      const lane = parseLane(await request(receipts,controller.signal,{timeout:5000}),25);
      if (pending !== controller) return;
      ({enabled,processing,runtime,items:recent} = lane);
    } catch (error) {
      if (pending !== controller) return;
      enabled = processing = undefined;
      if (error.status === 401 || error.status === 403) recent = [];
    }
    $('lane-status').textContent = recordingLane(enabled,processing,runtime);
    paintRecent();
  }

  function paintRecent() {
    const list = $('recent-recordings');
    list.replaceChildren();
    for (const row of recent) {
      const li = document.createElement('li');
      // Keep earlier receipts on a transient failure, without stale running claims.
      li.append(button(row.id,() => {
        if (!pending) lookup(row.id,100);
      }), ' · ' + processorSummary(row) || jobMessage(row.state, processing));
      list.append(li);
    }
  }

  async function refreshLane() {
    if (pending || (!noAuth && !token)) return;
    cancel();
    const controller = new AbortController();
    pending = controller;
    controls();
    try {
      await readLane(controller);
      if (pending === controller) {
        const selected = recent.find(row => row.id === jobInput.value);
        if (selected) showJob(selected,0,processing);
      }
    } finally {
      if (pending === controller) {
        pending = null;
        controls();
      }
    }
  }

  async function exchange(id, upload, show) {
    const controller = new AbortController();
    pending = controller;
    controls();
    try {
      const reply = upload ? await submit(request,upload,controller.signal) :
        await readReceipt(request,id,controller.signal);
      if (pending !== controller) return;
      // Terminal lookups do not need a readiness probe and never restart polling.
      if (upload || hasPendingWork(reply)) await readLane(controller);
      else if (recent.some(row => row.id === reply.id && row.state !== reply.state)) {
        recent = recent.map(row => row.id === reply.id ? {...row,state:reply.state} : row);
        paintRecent();
      }
      if (pending === controller) show(reply,processing);
    } catch (error) {
      if (pending !== controller) return;
      const message = (upload ? uploadGuardError(error) : undefined) ?? errors.get(error.status) ?? (upload ?
        '未能确认是否已接收。可先刷新已有记录，或用同一文件和同一录音时间手动再次提交。' :
        '暂时无法读取任务，稍后可手动查询。');
      if (!noAuth && (error.status === 401 || error.status === 403)) disconnect(message);
      else {
        status(message);
        if (error.status === 503) await readLane(controller);
      }
    } finally {
      if (pending === controller) {
        pending = null;
        controls();
      }
    }
  }

  const jobMessage = (state,processing) => audioState(state,processing,enabled) + '。';

  function showJob(job, remaining, processing, duplicate = false) {
    jobInput.value = job.id;
    const again = hasPendingWork(job) && enabled === true && processing === true;
    status((duplicate ? '此录音此前已接收。' : '') + (processorSummary(job) || jobMessage(job.state, processing)) +
      (again && remaining === 0 ? ' 自动查询已暂停，可手动查询。' : ''));
    if (again && remaining > 0) timer = setTimeout(() => lookup(job.id, remaining - 1), 3000);
    if (job.state === 'succeeded') {
      const {signal} = readback = new AbortController();
      void showResult({el,button,request,signal},job.id,results).catch(error => {
        if (!signal.aborted) results.textContent = resultError(error);
      });
    }
  }

  function lookup(id, remaining) {
    cancel();
    void exchange(id,undefined,(job,processing) => showJob(job,remaining,processing));
  }

  $('connect-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const candidate = tokenInput.value;
    tokenInput.value = '';
    if (noAuth || candidate.length !== 43 || !/^[A-Za-z0-9_-]{43}$/.test(candidate)) {
      status('请输入 43 位 Ear API 令牌。');
      return;
    }
    token = candidate;
    $('connect-form').hidden = true;
    $('recordings').hidden = false;
    $('disconnect').hidden = false;
    status('请选择文件并填写录音时间，或查询已有任务。');
    void refreshLane();
  });
  $('refresh-lane').addEventListener('click', () => void refreshLane());
  $('disconnect').addEventListener('click', () => disconnect('已清除令牌。'));
  window.addEventListener('pagehide', () => disconnect('请重新连接或查询任务。'));

  $('upload-form').addEventListener('submit', (event) => {
    event.preventDefault();
    if ((!noAuth && !token) || $('upload-fields').disabled) return;
    const options = audioUpload(fileInput.files[0],$('started-at').value,$('offset').value);
    if (!options) { status('请选择非空 WAV 或 M4A 文件，并填写明确的开始时间和 UTC 偏移。'); return; }
    cancel();
    status('正在上传录音，请保持页面打开…');
    void exchange(null,options,(job,processing) => {
      showJob(job, 100, processing, job.duplicate);
      $('upload-form').reset();
    });
  });
  $('lookup-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const id = jobInput.value.trim();
    if ((!noAuth && !token) || $('lookup-fields').disabled) return;
    if (!validJob(id)) { status('请输入完整任务编号。'); return; }
    status('正在读取处理状态…');
    lookup(id, 100);
  });

  void (async () => {
    try {
      const data = await session('/v1/session',new AbortController().signal);
      if (typeof data?.test_no_auth !== 'boolean') {
        status('此部署未开启录音上传。');
        return;
      }
      noAuth = data.test_no_auth;
      disconnect(noAuth ? '请选择文件并填写录音时间，或查询已有任务。' : '请输入录音所有者的 API 令牌。');
      if (noAuth) void refreshLane();
    } catch (_) { status('无法检查上传功能，请刷新页面后重试。'); }
  })();
})();
