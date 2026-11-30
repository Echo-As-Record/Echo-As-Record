(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory(require('../../../core/api/src/ear_api/static/module-ui.js'), require('./recording.js'));
  else root.EarWebModules.register('recording', factory(root.EarModuleUI, root.EarRecording));
})(typeof window !== 'undefined' ? window : globalThis, function (ui, recording) {
  'use strict';
  const label = '录音上传';
  const icon = `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
    <rect x="9" y="3" width="6" height="12" rx="3"/><path d="M5 10v2a7 7 0 0 0 14 0v-2M12 19v3m-3 0h6"/>
  </svg>`;
  const formMarkup = `
    <form id="module-audio-form" method="post" autocomplete="off" hidden>
      <fieldset id="module-audio-fields">
        <legend>上传一段录音</legend>
        <p>提供录音的实际开始时间与 UTC 偏移。此入口不接收 GPS，不会自动提交旧录音。</p>
        <label for="module-audio-file">录音文件（WAV 或 M4A）</label>
        <input id="module-audio-file" type="file" accept=".wav,.m4a,audio/wav,audio/mp4" required>
        <label for="module-audio-start">录音开始时间（当地时间）</label>
        <input id="module-audio-start" type="datetime-local" step="1" required>
        <label for="module-audio-offset">当地时间的 UTC 偏移（例如 +08:00）</label>
        <input id="module-audio-offset" type="text" placeholder="+08:00" maxlength="6" required spellcheck="false">
        <button type="submit">上传录音</button>
      </fieldset>
    </form>`;
  const {endpoint, allows, audioState, audioUpload, recordingLane, readLane, readReceipt, submit, uploadGuardError, showResult, resultError} = recording;
  const {errorText} = ui;
  function writeError(error) {
    if ([401,403,404].includes(error.status)) return errorText(error);
    if (error.status === 413) return '所选文件超过此部署的大小上限。';
    if (error.status === 415) return '不支持所选文件格式。';
    if (error.status === 422) return '文件格式或开始时间不符合要求。';
    if (error.status === 409) return '提交与已有记录冲突，请核对文件及录音时间。';
    if (error.status === 429) return '已有上传正在接收，请稍后手动重试。';
    return '未能确认收件。请先刷新并核对已有记录；页面不会自动重试。';
  }
  function mount(ctx) {
    const {win, el, button, route, signal, request, navigate} = ctx;
    const {$, status, listStatus, detail, upload, refresh, list, active, receiptItem} = ui.uploadPanels(ctx,label,'任务',formMarkup);
    const form = $('module-audio-form');
    const {receipt, invalidReceipt} = route;
    let enabled, processing, busy = false, loading = false, readController;
    signal.addEventListener('abort',() => readController?.abort(),{once:true});
    const canWrite = () => enabled === true && !receipt && !invalidReceipt;
    function paint() {
      upload.hidden = form.hidden = !canWrite();
      $('module-audio-fields').disabled = !canWrite() || busy;
      refresh.disabled = busy || loading;
    }
    async function load() {
      if (!active() || busy || loading) return;
      readController?.abort(); readController = new win.AbortController();
      const readSignal = readController.signal;
      loading = true; enabled = processing = undefined; paint();
      listStatus.textContent = '正在读取上传记录…';
      list.replaceChildren(); detail.replaceChildren();
      status.textContent = invalidReceipt ? '记录编号无效。' : '正在读取…';
      try {
        const lane = readLane(await request(endpoint,readSignal,{timeout:5000}));
        if (readSignal.aborted) return;
        ({enabled,processing} = lane);
        const count = lane.items.length ? `近期记录：${lane.items.length} 项。` : '暂无上传记录。';
        listStatus.textContent = recordingLane(enabled,processing) + ' ' + count;
        list.replaceChildren(...lane.items.map(row => receiptItem(row.id,`任务 · ${row.id.slice(-8)}`,
          audioState(row.state,processing,enabled),row.received_at ?? row.created_at)));
      } catch (error) {
        if (!readSignal.aborted) listStatus.textContent = recordingLane() + ' ' + errorText(error);
      }
      try {
        if (readSignal.aborted || invalidReceipt) return;
        if (!receipt) { status.textContent = recordingLane(enabled,processing); return; }
        const row = await readReceipt(request,receipt,readSignal);
        if (readSignal.aborted) return;
        detail.replaceChildren(el('p',null,audioState(row.state,processing,enabled)),el('p','subtle',`任务编号：${row.id}`));
        if (row.state === 'succeeded') {
          const output = el('div');
          await showResult({el,button,request,signal:readSignal},row.id,output);
          if (!readSignal.aborted) detail.append(...output.childNodes);
        }
        if (!readSignal.aborted) status.textContent = '';
      } catch (error) {
        if (!readSignal.aborted) status.textContent = detail.childElementCount ? resultError(error) : errorText(error);
      } finally {
        loading = false; if (active()) paint();
      }
    }
    refresh.addEventListener('click',load);
    form.addEventListener('submit',async e => {
      e.preventDefault();
      if (!active() || busy || !canWrite()) return;
      const options = audioUpload($('module-audio-file').files[0],$('module-audio-start').value,$('module-audio-offset').value);
      if (!options) { status.textContent = '请选择非空 WAV 或 M4A 文件，并填写明确的开始时间和 UTC 偏移。'; return; }
      busy = true; paint(); status.textContent = '正在上传录音，请保持页面打开…';
      try {
        const row = await submit(request,options,signal);
        if (active()) navigate(row.id,row.duplicate ? '此录音此前已收件。' : '录音已收件。');
      } catch (error) {
        if (active()) status.textContent = uploadGuardError(error) ?? writeError(error);
      } finally {
        busy = false; if (active()) paint();
      }
    });
    return load();
  }
  return {label, icon, allows, mount};
});
