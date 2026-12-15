/* Browser-only helpers and narrowly scoped shared routes for trusted views. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.EarModuleUI = factory();
})(typeof window !== 'undefined' ? window : globalThis, function () {
  'use strict';
  const isId = value => typeof value === 'string' && /^[a-f0-9]{8}-[a-f0-9]{4}-7[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/.test(value);
  const validCursor = value => typeof value === 'string' && value.length > 0 && value.length <= 512 && !/[\u0000-\u001f\u007f]/.test(value);
  function utc(stamp) {
    if (typeof stamp !== 'string' || !/^(?!0000)\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$/.test(stamp)) return null;
    const ms = Date.parse(stamp);
    return Number.isFinite(ms) && new Date(ms).toISOString().slice(0,19) === stamp.slice(0,19) ? ms : null;
  }
  // Older backends publish no manual-window limit. Never infer a day from
  // a managed account, UI asset version, manifest prose, or a saved interval.
  const manualWindowSeconds = value => Number.isInteger(value) && value >= 1 && value <= 86400 ? value : 900;
  const windowLabel = seconds => seconds % 3600 === 0 ? `${seconds/3600} 小时` : seconds % 60 === 0 ? `${seconds/60} 分钟` : `${seconds} 秒`;
  function utcMicros(stamp) {
    const ms = utc(stamp);
    if (ms === null) return null;
    const fraction = stamp.slice(19,-1).slice(1).padEnd(6,'0');
    return BigInt(ms) * 1000n + BigInt(fraction.slice(3));
  }
  function windowMicros(interval) {
    const start = utcMicros(interval?.start), end = utcMicros(interval?.end);
    return start === null || end === null || end <= start ? null : end - start;
  }
  function fitsManualWindow(interval, advertised) {
    const duration = windowMicros(interval);
    return duration !== null && duration <= BigInt(manualWindowSeconds(advertised)) * 1000000n;
  }
  // The text editor uses shared record endpoints, never arbitrary non-namespaced queries.
  function transcriptRequest(method, path) {
    const match = typeof path === 'string' && /^\/v1\/records\/transcript_segment\/([^/]+)(.*)$/.exec(path);
    if (!match || !isId(match[1])) return false;
    if (method === 'PATCH') return match[2] === '/text';
    return method === 'GET' && (!match[2] || /^\/history\?after_version=\d{1,10}&limit=10$/.test(match[2]));
  }
  const receiptId = id => typeof id === 'string' && /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/.test(id);
  const deviceSource = value => typeof value === 'string' && value.length <= 128 && /^(phone|desktop):[A-Za-z0-9_-]+$/.test(value);
  const MAX_AUDIO = 256 * 1024 * 1024;
  function materialRequest(method, path) {
    if (typeof path !== 'string' || path.length > 4096 || /[\s#]/.test(path)) return false;
    const [base, raw] = path.split('?'), params = new URLSearchParams(raw);
    if (raw !== undefined && (!raw || path !== base + '?' + params)) return false;
    const keys = [...params.keys()];
    if (new Set(keys).size !== keys.length) return false;
    if (base === '/v1/materials') {
      if (method !== 'GET' || params.get('kind') !== 'recording_audio' ||
          keys.some(k => !['kind','source','since','until','before'].includes(k)) ||
          (params.has('source') && !deviceSource(params.get('source'))) ||
          (params.has('before') && !receiptId(params.get('before')))) return false;
      if (!params.has('since') && !params.has('until')) return true;
      const start = utc(params.get('since')), end = utc(params.get('until'));
      return start !== null && end !== null && start < end && end - start <= 26 * 3600000;
    }
    const match = /^\/v1\/materials\/([^/]+)(?:\/(content|processing|records))?$/.exec(base);
    if (!match || !receiptId(match[1])) return false;
    if (method === 'DELETE') return !match[2] && !keys.length;
    if (method !== 'GET' || !match[2]) return false;
    if (!keys.length) return true;
    return match[2] === 'records' && keys.length === 2 && ['transcript','ambient'].includes(params.get('part')) && validCursor(params.get('cursor'));
  }
  async function recordingBlob(win, res) {
    const bytes = Number(res.headers.get('content-length')), type = res.headers.get('content-type');
    if (res.status !== 200 || !Number.isSafeInteger(bytes) || bytes <= 0 || bytes > MAX_AUDIO ||
        !['audio/mp4','audio/wav'].includes(type) || !res.body) {
      await res.body?.cancel(); throw Error('Unexpected recording');
    }
    const reader = res.body.getReader(), parts = [];
    let read = 0;
    try {
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        read += value.byteLength;
        if (read > bytes) { await reader.cancel(); throw Error('Recording exceeds announced size'); }
        parts.push(value);
      }
      if (read !== bytes) throw Error('Incomplete recording');
      return new win.Blob(parts, {type});
    } finally { reader.releaseLock(); }
  }
  function scopedRequest(win, allows, getToken, authFailure = () => {}, queryModule = null, capabilities = []) {
    // Only the server's mounted view selects shared routes. A module's own allows()
    // can narrow those routes but never grant one, even for a known module ID.
    const helpers = new Set(queryModule !== null && Array.isArray(capabilities) ? capabilities : []);
    return async (path, signal, {method: requested, body, headers, timeout = 15000} = {}) => {
      const method = requested ?? (body === undefined ? 'GET' : 'POST');
      if (!allows(method,path)) throw Error('Unexpected module request');
      const material = typeof path === 'string' && path.startsWith('/v1/materials');
      if (material && (!helpers.has(method === 'DELETE' ? 'material.delete' : 'material.read') ||
          !materialRequest(method,path) || body !== undefined || headers !== undefined)) throw Error('Unexpected recording request');
      const binary = material && path.endsWith('/content');
      const transcript = typeof path === 'string' && path.startsWith('/v1/records/transcript_segment/');
      if (transcript && (!helpers.has(method === 'PATCH' ? 'transcript.edit' : 'transcript.read') ||
          !transcriptRequest(method,path))) throw Error('Unexpected transcript request');
      const shared = material || transcript;
      if (method !== (body === undefined ? 'GET' : 'POST') &&
          !(material && method === 'DELETE') && !(shared && method === 'PATCH' && typeof body === 'string')) throw Error('Unexpected module method');
      if (queryModule !== null && !shared) {
        const localQuery = typeof path === 'string' && /^\/v1\/[a-z][a-z0-9-]*(?:\/[a-z0-9-]+)*(?:\?[^\s#]*)?$/.test(path);
        if (method !== 'GET' || !/^[a-z][a-z0-9_]{0,54}$/.test(queryModule) || !localQuery) {
          throw Error('Unexpected module query');
        }
        path = '/v1/apps/' + queryModule + path.slice(3);
      }
      const token = getToken(); // Do not expose the token to the adapter.
      const requestHeaders = {Accept:binary ? 'audio/mp4, audio/wav' : 'application/json', ...headers};
      if (token !== null) requestHeaders.Authorization = 'Bearer ' + token;
      const res = await win.fetch(path, {method, body, headers:requestHeaders,
        mode:'same-origin', redirect:'error', credentials:'omit', cache:'no-store', referrerPolicy:'no-referrer',
        signal:win.AbortSignal.any([signal,win.AbortSignal.timeout(timeout)])});
      if (!res.ok) {
        if (res.status === 401 && !signal.aborted) authFailure();
        if (method === 'POST' && res.status === 507) {
          const data = await res.json().catch(() => null);
          // Only pass the known code, never error text or other response fields.
          if (data?.code === 'recording_trial_storage_full') {
            throw {status:507, code:'recording_trial_storage_full'};
          }
        }
        throw {status:res.status};
      }
      if (binary) return recordingBlob(win, res);
      if (material && method === 'DELETE') {
        if (res.status !== 204) throw Error('Deletion not confirmed');
        return null;
      }
      return res.json();
    };
  }
  function errorText(error) {
    if (error.status === 401) return '连接或令牌已失效，请重新连接。';
    if (error.status === 403) return '当前身份无权访问此入口或记录。';
    if (error.status === 404) return '未找到记录，或此入口未开放。';
    return '暂时无法读取，请刷新记录后重试。';
  }

  // Shared presentation for these two built-in upload panels, not a registry/data schema.
  function uploadPanels(ctx, title, receiptTitle, formMarkup) {
    const {sidebar, reader, el, link, route, notice, href, navigate, signal} = ctx;
    sidebar.innerHTML = `<div class="list-head module-list-head">
      <h2 id="results-module-list-heading"></h2><a id="module-upload-view">新上传</a>
      <button id="module-refresh" type="button">刷新记录</button></div>
      <p id="module-list-status" class="settings-nav-status subtle" role="status"></p>
      <ul id="module-receipts" class="module-receipts" aria-label="上传记录"></ul>`;
    reader.innerHTML = `<h2 id="results-module-heading"></h2>
      <p id="module-receipt-notice" class="subtle" role="status"></p>
      <p id="module-status" class="subtle" role="status"></p>
      <div id="module-upload-panel" hidden>${formMarkup}</div><div id="module-detail" hidden></div>`;
    const $ = id => reader.querySelector('#' + id) || sidebar.querySelector('#' + id);
    $('results-module-list-heading').textContent = receiptTitle + '列表';
    $('results-module-heading').textContent = title + (route.receipt ? ' · ' + receiptTitle + '详情' : '');
    $('module-receipt-notice').textContent = notice;
    const refresh = $('module-refresh'), list = $('module-receipts'), detail = $('module-detail');
    const upload = $('module-upload-panel'), status = $('module-status'), listStatus = $('module-list-status');
    const newLink = link($('module-upload-view').textContent,href(null),'day',() => navigate(null));
    newLink.id = 'module-upload-view';
    if (!route.receipt && !route.invalidReceipt) newLink.setAttribute('aria-current','page');
    $('module-upload-view').replaceWith(newLink);
    detail.hidden = !route.receipt;
    const active = () => !signal.aborted;
    function receiptItem(id, label, description, stamp) {
      const li = el('li'), a = link(label,href(id),'day',() => navigate(id));
      if (route.receipt === id) a.setAttribute('aria-current','page');
      a.append(el('small',null,description));
      if (utc(stamp) !== null) {
        const small = el('small'), time = el('time',null,stamp);
        time.dateTime = stamp; small.append(time); a.append(small);
      }
      li.append(a); return li;
    }
    return {$, refresh, list, detail, upload, status, listStatus, active, receiptItem};
  }
  return {isId, validCursor, utc, receiptId, deviceSource, materialRequest, MAX_AUDIO, manualWindowSeconds, windowLabel, windowMicros, fitsManualWindow, scopedRequest, errorText, uploadPanels};
});
