(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory(require('../../../core/api/src/ear_api/static/module-ui.js'), require('./recording.js'));
  else root.EarWebModules.register('recording', factory(root.EarModuleUI, root.EarRecording));
})(typeof window !== 'undefined' ? window : globalThis, function (ui, recording) {
  'use strict';
  const label = '录音上传';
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
  const {receipts, processorSummary, audioState, audioUpload, recordingLane, readLane, readReceipt, submit, uploadGuardError, showResult, resultError} = recording;
  const {errorText, isId} = ui;
  const feedback = '/v1/feedback';
  const runStatus = new Map([
    ['queued','提取任务已排队。'], ['running','正在提取。'], ['retry_wait','提取任务等待服务重试。'],
    ['waiting_attribution','提取任务正在等待归因。'], ['blocked','提取任务受阻。'],
    ['failed','提取任务失败。'], ['succeeded','提取运行已确认完成；可到「活动与笔记」查看已有结果。'],
  ]);
  const statusPath = id => `${feedback}/${id}/status`;
  let extractionAccess;
  function allows(method, path) {
    if (recording.allows(method,path)) return true;
    const access = extractionAccess;
    if (!access || access.signal.aborted) return false;
    if (access.action === 'submit') return method === 'POST' && path === feedback;
    return access.action === 'status' && method === 'GET' && isId(access.id) && path === statusPath(access.id);
  }
  function newRequestId(win) {
    const b = win.crypto.getRandomValues(new Uint8Array(16));
    let ms = Date.now();
    for (let i = 5; i >= 0; i--, ms = Math.floor(ms / 256)) b[i] = ms % 256;
    b[6] = (b[6] & 15) | 0x70;
    b[8] = (b[8] & 63) | 0x80;
    const groups = [b.slice(0,4), b.slice(4,6), b.slice(6,8), b.slice(8,10), b.slice(10)];
    return groups.map(group => Array.from(group,n => n.toString(16).padStart(2,'0')).join('')).join('-');
  }
  function extractionPanel({win, el, button, request, signal}, ranges, access, setBusy) {
    const panel = el('section','module-result-part');
    const summary = el('p','subtle','提取所选时段内已确认的转写。可从导航栏打开「活动与笔记」浏览结果。');
    const label = el('label',null,`提取时段（UTC，每次最多 ${ui.windowLabel(ranges.seconds)}）`);
    // Avoid building an unbounded dropdown for exceptionally long recordings.
    const numbered = ranges.count > 256;
    const selection = el(numbered ? 'input' : 'select'); selection.id = 'recording-extraction-window';
    const selectedRange = () => ranges.at(numbered ? selection.valueAsNumber - 1 : selection.selectedIndex);
    if (numbered) {
      selection.type = 'number'; selection.min = '1'; selection.max = String(ranges.count); selection.step = '1'; selection.value = '1';
      const preview = el('span');
      const update = () => { const r = selectedRange(); preview.textContent = r ? `${r.start} — ${r.end}` : '请选择有效时段。'; };
      selection.addEventListener('input', update); update();
      label.append(` 1–${ranges.count}：`,selection,preview);
    } else {
      for (let i=0; i<ranges.count; i++) {
        const range = ranges.at(i), option = el('option',null,`${range.start} — ${range.end}`);
        option.value = String(i); selection.append(option);
      }
      label.append(selection);
    }
    label.hidden = ranges.count < 2;
    const status = el('p','subtle'); status.id = 'recording-extraction-status'; status.setAttribute('role','status');
    let body, terminal = false;
    function paint() {
      extract.hidden = !!access.id;
      extract.disabled = refresh.disabled = !!access.action;
      refresh.hidden = !access.id;
      selection.disabled = !!body;
      changeWindow.hidden = ranges.count < 2 || !terminal;
      changeWindow.disabled = !!access.action;
    }
    async function act(action, operation) {
      if (signal.aborted || access.action || extractionAccess !== access || !panel.isConnected) return;
      access.action = action; setBusy(true); paint();
      try { await operation(); }
      finally { access.action = null; if (!signal.aborted) { setBusy(false); paint(); } }
    }
    const extract = button('提取笔记', () => act('submit', async () => {
      if (access.id) return;
      try {
        // Preserve the exact body in view memory once a user attempts a submission.
        const selected = selectedRange();
        if (!selected) throw Error();
        body ??= JSON.stringify({request_id:newRequestId(win),module:'extraction',command:{kind:'extract',interval:selected}});
        paint();
        status.textContent = '正在提交提取请求…';
        const data = await request(feedback,signal,{body,headers:{'Content-Type':'application/json'}});
        if (signal.aborted) return;
        if (data?.status !== 'accepted' || data.business_status !== 'pending' || data.integration !== 'existing_command' ||
            !isId(data.feedback_id) || data.feedback_id !== data.root_feedback_id) throw Error();
        access.id = data.feedback_id;
        status.textContent = '提取请求已收件，尚未确认完成。';
      } catch (error) {
        if (signal.aborted) return;
        status.textContent = [401,403].includes(error.status) ? errorText(error) :
          error.status === 409 ? '当前区间或请求与已保存的确认不一致。请到应用管理查看原请求和状态，不要重复提交。' :
          '未能确认提取请求是否收件。可在此页手动重试同一请求；页面不会自动重试。';
        extract.textContent = '重试提交';
      }
    }));
    extract.id = 'recording-extract';
    const refresh = button('刷新提取状态', () => act('status', async () => {
      if (!access.id) return;
      try {
        const data = await request(statusPath(access.id),signal);
        if (signal.aborted) return;
        if (data?.feedback_id !== access.id || data.integration !== 'existing_command') throw Error();
        if (data.status === 'pending' && data.completion_source === null) {
          status.textContent = '提取请求已收件，尚未确认完成。'; return;
        }
        if (data.completion_source !== 'extraction_run' || !isId(data.run_id) || !runStatus.has(data.status)) throw Error();
        terminal = ['succeeded','failed','blocked'].includes(data.status);
        status.textContent = runStatus.get(data.status);
      } catch (error) {
        if (!signal.aborted) status.textContent = '未能确认提取状态。' + errorText(error);
      }
    }));
    refresh.id = 'recording-extraction-refresh';
    const changeWindow = button('选择另一时段', () => {
      if (!terminal || access.action || signal.aborted) return;
      body = undefined; access.id = null; terminal = false; status.textContent = '';
      extract.textContent = '提取笔记'; paint(); selection.focus();
    });
    panel.append(el('h4',null,'提取笔记'),summary,label,extract,refresh,changeWindow,status); paint();
    return panel;
  }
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
    const {win, el, button, route, session, signal, request, navigate} = ctx;
    const {$, status, listStatus, detail, upload, refresh, list, active, receiptItem} = ui.uploadPanels(ctx,label,'任务',formMarkup);
    if (ctx.settingsLink) $('results-module-heading').after(ctx.settingsLink);
    const form = $('module-audio-form');
    const {receipt, invalidReceipt} = route;
    let enabled, processing, busy = false, loading = false, readController;
    let extractPanel, extractInterval;
    const access = receipt && session?.managed_account_runtime === true && ctx.manualExtractAvailable !== false ? {signal} : null;
    signal.addEventListener('abort',() => {
      readController?.abort();
      if (extractionAccess === access) extractionAccess = null;
    },{once:true});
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
      let runtime;
      loading = true; enabled = processing = undefined; paint();
      listStatus.textContent = '正在读取上传记录…';
      list.replaceChildren(); detail.replaceChildren();
      status.textContent = invalidReceipt ? '记录编号无效。' : '正在读取…';
      try {
        const lane = readLane(await request(receipts,readSignal,{timeout:5000}));
        if (readSignal.aborted) return;
        ({enabled,processing,runtime} = lane);
        const count = lane.items.length ? `近期记录：${lane.items.length} 项。` : '暂无上传记录。';
        listStatus.textContent = recordingLane(enabled,processing,runtime) + ' ' + count;
        list.replaceChildren(...lane.items.map(row => receiptItem(row.id,`任务 · ${row.id.slice(-8)}`,
          processorSummary(row) || audioState(row.state,processing,enabled),row.received_at ?? row.created_at)));
      } catch (error) {
        if (!readSignal.aborted) listStatus.textContent = recordingLane() + ' ' + errorText(error);
      }
      try {
        if (readSignal.aborted || invalidReceipt) return;
        if (!receipt) { status.textContent = recordingLane(enabled,processing,runtime); return; }
        const row = await readReceipt(request,receipt,readSignal);
        if (readSignal.aborted) return;
        detail.replaceChildren(el('p',null,processorSummary(row) || audioState(row.state,processing,enabled)),el('p','subtle',`任务编号：${row.id}`));
        if (row.state === 'succeeded') {
          const output = el('div');
          const interval = await showResult({el,button,request,signal:readSignal},row.id,output);
          if (readSignal.aborted) return;
          detail.append(...output.childNodes);
          const speechReady = !Array.isArray(row.processors) ||
            row.processors.some(item => item?.phase === 'speech' && item.state === 'succeeded');
          const ranges = access && speechReady && recording.extractionWindows(interval,ctx.manualWindowSeconds);
          if (ranges) {
            if (!extractPanel) {
              extractInterval = interval;
              extractPanel = extractionPanel(ctx,ranges,access,value => { busy = value; paint(); });
            }
            if (extractInterval.start === interval.start && extractInterval.end === interval.end) {
              extractionAccess = access;
              detail.append(extractPanel);
            }
          }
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
  return {label, allows, mount};
});
