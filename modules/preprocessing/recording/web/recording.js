(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory(require('../../../core/api/src/ear_api/static/module-ui.js'));
  else if (root.EarModuleUI) root.EarRecording = factory(root.EarModuleUI);
})(typeof window !== 'undefined' ? window : globalThis, function (ui) {
  'use strict';
  const endpoint = '/v1/recording-uploads';
  const receipts = '/v1/client-support/recording-receipts';
  // Allow the server's maximum body budget (1800 s) plus admission/verification.
  const uploadTimeout = 2000000;
  const {isId, validCursor, utc:moduleUtc, errorText} = ui;
  const standalone = {id:'recording-upload-link',label:'独立录音上传',href:'/recording-upload/',
    available:session => session?.recording_upload === true};
  const JOB_STATES = new Map([
    ['queued', '已接收，等待处理'], ['processing', '任务报告正在处理'],
    ['committing', '任务报告正在确认入库'], ['succeeded', '已收件；请以发布结果为准'],
    ['failed', '任务报告处理失败'], ['blocked', '入库结果未知，已暂停自动处理。请联系部署者核对，不要重新上传']
  ]);
  function audioState(state, processing, enabled) {
    if (!JOB_STATES.has(state)) return '任务状态未知';
    if (activeState(state)) {
      if (enabled === false) return '已接收；处理已暂停';
      if (processing === false) return '已接收；当前仅收件';
      if (processing !== true) return '已接收；处理状态尚未确认';
    }
    return JOB_STATES.get(state);
  }
  function recordingLane(enabled, processing, runtime) {
    if (enabled === true && runtime) {
      if (runtime.state === 'paused') return '自动处理已暂停，仍可上传录音；重新开启后将继续处理队列。';
      const device = runtime.device === 'npu' ? '昇腾 NPU' : runtime.device === 'cuda' ? 'GPU' : 'CPU';
      if (runtime.state === 'starting') return `正在检查本地解码器和识别模型（${device}）。`;
      if (runtime.state === 'unavailable') return '本地录音处理暂不可用，请检查模块发行包、隔离支持和计算资源。';
      if (runtime.state === 'waiting' && !processing) return '已收件，等待本地处理服务。';
      if (runtime.state === 'ready' && processing) return `本地录音处理已就绪（${device}），只自动处理首次激活后新收到的录音。`;
    }
    if (enabled === false) return '录音上传已停用，处理已暂停；仍可查看已有记录。';
    if (enabled !== true || typeof processing !== 'boolean') return '暂时无法确认录音处理状态。';
    return processing ? '录音处理服务已就绪；结果须等待入库确认。' : '录音处理未就绪，当前仅收件。';
  }
  function audioUpload(file, time, offset) {
    const media = /\.m4a$/i.test(file?.name ?? '') ? 'audio/mp4' : /\.wav$/i.test(file?.name ?? '') ? 'audio/wav' : null;
    if (!media || !file.size) return null;
    if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?$/.test(time) ||
        !/^[+-](?:[01]\d|2[0-3]):[0-5]\d$/.test(offset) || offset === '-00:00') return null;
    const local = time + (time.length === 16 ? ':00' : '');
    return moduleUtc(local + 'Z') !== null ? {body:file, headers:{'Content-Type':media, 'X-Recording-Started-At':local + offset}} : null;
  }
  const validReceipt = row => isId(row?.id) && JOB_STATES.has(row.state);
  const activeState = state => ['queued','processing','committing'].includes(state);
  function allows(method, path) {
    if (path === endpoint) return method === 'GET' || method === 'POST';
    if (path === receipts || path.startsWith(receipts + '/')) {
      return method === 'GET' && (path === receipts || isId(path.slice(receipts.length + 1)));
    }
    if (method !== 'GET' || !path.startsWith(endpoint + '/')) return false;
    const [target,query] = path.slice(endpoint.length + 1).split('?');
    const [id,child,...rest] = target.split('/');
    if (!isId(id) || rest.length) return false;
    if (child === undefined) return query === undefined;
    if (child !== 'result') return false;
    if (query === undefined) return true;
    if (path.indexOf('?') !== path.lastIndexOf('?')) return false;
    const q = new URLSearchParams(query);
    if (q.get('limit') !== '16') return false;
    return q.size === 1 || (q.size === 3 && ['transcript','ambient'].includes(q.get('part')) && validCursor(q.get('cursor')));
  }
  function readLane(data, max = 250) {
    if (typeof data?.enabled !== 'boolean' || !Array.isArray(data.items) || data.items.length > max ||
        !data.items.every(validReceipt) || new Set(data.items.map(row => row.id)).size !== data.items.length) throw Error();
    return {enabled:data.enabled, processing:data.enabled && typeof data.processing === 'boolean' ? data.processing : undefined,
      ...(data.runtime ? {runtime:data.runtime} : {}), items:data.items};
  }
  function failureSummary(item) {
    if (item?.state !== 'failed') return '';
    if (item.error === 'audio_decode_failed') return '音频解码失败';
    if (item.error === 'audio_duration_mismatch') return '录音声明时长与解码时长不符';
    return '';
  }
  function processorSummary(row) {
    if (row?.state === 'failed' || !Array.isArray(row?.processors)) return failureSummary(row);
    return row.processors.flatMap(item => {
      const label = {speech:'转写与说话人',ambient:'环境音'}[item?.phase];
      const state = item.state === 'succeeded' ? '已完成' : item.error === 'processing_retry'
        ? '等待重试' : failureSummary(item) || JOB_STATES.get(item.state);
      return label && state ? [`${label}：${state}`] : [];
    }).join('；');
  }
  const hasPendingWork = row => activeState(row.state) ||
    (Array.isArray(row.processors) && row.processors.some(item => activeState(item?.state)));
  async function readReceipt(request, id, signal) {
    const row = await request(`${receipts}/${id}`,signal,{timeout:20000});
    if (!validReceipt(row) || row.id !== id) throw Error();
    return row;
  }
  async function submit(request, options, signal) {
    const row = await request(endpoint,signal,{...options,timeout:uploadTimeout});
    if (!validReceipt(row) || typeof row.duplicate !== 'boolean') throw Error();
    return row;
  }
  function uploadGuardError(error) {
    if (error.status === 408) return '接收录音超时。';
    if (error.status === 507 && error.code === 'recording_trial_storage_full') return '试用存储已到上限，请联系部署者。';
    if (error.status === 507) return '录音暂存空间不足。请联系部署者检查后再手动重试。';
    if (error.name === 'TimeoutError') return '等待收件回执超时。未能确认收件，请先刷新并核对已有记录；页面不会自动重试。';
  }
  function extractionWindows(interval, advertised) {
    const seconds = ui.manualWindowSeconds(advertised), span = ui.windowMicros(interval);
    if (span === null) return null;
    const step = BigInt(seconds) * 1000000n;
    const count = Number((span + step - 1n) / step);
    // A boundary is an integral number of seconds from the original start.
    // Keep its full fractional UTC precision (including sub-millisecond text).
    const boundary = i => i === 0 ? interval.start : i === count ? interval.end :
      new Date(moduleUtc(interval.start) + i * seconds * 1000).toISOString().slice(0,19) + interval.start.slice(19);
    return {count, seconds, at:i => Number.isSafeInteger(i) && i >= 0 && i < count
      ? {start:boundary(i), end:boundary(i+1)} : null};
  }
  function intervalOk(row) {
    if (!isId(row?.id)) return false;
    const start = moduleUtc(row.start), end = moduleUtc(row.end);
    return start !== null && end !== null && end >= start;
  }
  async function showResult({el,button,request,signal}, id, target) {
    const base = `${endpoint}/${id}/result`;
    const data = await request(base + '?limit=16',signal);
    if (signal.aborted) return;
    if (!intervalOk(data?.recording)) throw Error();
    const output = el('section');
    output.append(el('h3',null,'已确认入库的录音结果'),
      el('p','subtle',`录音时间（UTC）：${data.recording.start} — ${data.recording.end}`));
    if (data.recognition_gaps !== undefined) {
      const gaps = data.recognition_gaps;
      if (!Array.isArray(gaps) || !gaps.length || !gaps.every(pair => Array.isArray(pair) && pair.length === 2 &&
          pair.every(t => moduleUtc(t) !== null) && moduleUtc(pair[0]) < moduleUtc(pair[1]))) throw Error();
      const details = el('details');
      details.append(el('summary',null,`仅部分识别：${gaps.length} 个片段未能识别，不代表静音。查看缺口（UTC）`));
      for (const [start,end] of gaps) details.append(el('p','subtle',`${start} — ${end}`));
      output.append(details);
    }
    function resultPage(name, data, section, seen) {
      const part = data?.[name];
      if (!intervalOk(data?.recording) || data.recording.id !== recordingId || !Array.isArray(part?.items) ||
          part.items.length > 16 || (part.next_cursor !== null && !validCursor(part.next_cursor)) ||
          seen.has(part.next_cursor) || !part.items.every(row => intervalOk(row) && (name === 'transcript' ?
            typeof row.text === 'string' && typeof row.speaker?.label === 'string' && isId(row.speaker.local_id) :
            typeof row.label === 'string'))) throw Error();
      for (const row of part.items) {
        const li = el('li');
        let label = name === 'transcript' ? row.speaker.label : row.label;
        if (name === 'transcript' && row.speaker.person_id === null) label += ` · 局部标识 ${row.speaker.local_id.slice(-8)}`;
        li.append(el('div', 'subtle', `${row.start} — ${row.end}`), el('div', null, label));
        if (name === 'transcript') li.append(el('p', 'module-result-text', row.text));
        section.list.append(li);
      }
      section.empty.hidden = section.list.childElementCount !== 0 || part.next_cursor !== null;
      const next = part.next_cursor;
      section.more.replaceChildren();
      if (next === null) return;
      const more = button('加载更多' + section.title, async () => {
        if (more.disabled || signal.aborted) return;
        more.disabled = true; section.notice.textContent = '正在读取…';
        const q = new URLSearchParams({part:name, limit:'16', cursor:next});
        try {
          const page = await request(`${base}?${q}`, signal);
          if (signal.aborted || !section.more.contains(more)) return;
          // Count only pages actually received and rendered, so a failed GET may be retried.
          resultPage(name,page,section,new Set([...seen,next]));
          section.notice.textContent = '已读取更多' + section.title + '。';
          (section.more.firstElementChild || section.notice).focus();
        } catch (error) {
          if (signal.aborted || !section.more.contains(more)) return;
          section.notice.textContent = errorText(error); more.disabled = false;
        }
      });
      section.more.append(more);
    }
    const recordingId = data.recording.id;
    for (const [name,title] of [['transcript','转写'],['ambient','环境音']]) {
      const part = el('section','module-result-part');
      const section = {title,list:el('ol','module-result-rows'),empty:el('p','subtle',`没有可显示的${title}。`),
        more:el('div'),notice:el('p','subtle')};
      section.notice.setAttribute('role','status'); section.notice.tabIndex = -1;
      part.append(el('h4',null,title),section.list,section.empty,section.more,section.notice);
      resultPage(name,data,section,new Set()); output.append(part);
    }
    target.replaceChildren(output);
    return {start:data.recording.start, end:data.recording.end};
  }
  const resultError = error => error.status === 404 ? '没有可确认的已发布结果。' : errorText(error);
  return {endpoint, receipts, processorSummary, hasPendingWork, standalone, extractionWindows, allows, activeState, audioState, recordingLane, audioUpload, readLane, readReceipt, submit, uploadGuardError, showResult, resultError};
});
