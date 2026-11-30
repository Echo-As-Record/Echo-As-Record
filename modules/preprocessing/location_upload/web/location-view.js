(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory(require('../../../core/api/src/ear_api/static/module-ui.js'));
  else root.EarWebModules.register('location', factory(root.EarModuleUI));
})(typeof window !== 'undefined' ? window : globalThis, function (ui) {
  'use strict';
  const endpoint = '/v1/location-uploads';
  const label = '位置上传';
  const icon = `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
    <path d="M20 10c0 5-8 11-8 11S4 15 4 10a8 8 0 1 1 16 0Z"/><circle cx="12" cy="10" r="2.8"/>
  </svg>`;
  const GPS_LIMIT = 128;
  const {isId, utc:moduleUtc, errorText} = ui;
  function allows(method, path) {
    if (path === endpoint) return method === 'GET' || method === 'POST';
    if (method === 'POST') return path === endpoint + '/preview';
    return method === 'GET' && path.startsWith(endpoint + '/') && isId(path.slice(endpoint.length + 1));
  }
  function locationState(state) { return state === 'processed' ? '地点归属已有结果' : '已接收；地点归属结果尚未齐备'; }
  function validPoints(data, details) {
    return Number.isInteger(data?.point_count) && data.point_count >= 1 && data.point_count <= GPS_LIMIT &&
      Array.isArray(data.points) && data.points.length === data.point_count && data.points.every(row =>
        row && moduleUtc(row.sampled_at) !== null &&
        Number.isFinite(row.latitude) && Math.abs(row.latitude) <= 90 &&
        Number.isFinite(row.longitude) && Math.abs(row.longitude) <= 180 &&
        (!details || row.place_label === null || (typeof row.place_label === 'string' && row.place_label.length <= 512)));
  }

  const formMarkup = `
    <form id="module-gps-form" method="post" autocomplete="off" hidden>
      <fieldset id="module-gps-fields">
        <legend>选择 GPS JSON 文件</legend>
        <p id="module-gps-help">可手动选取历史采样点。每个文件包含 1–128 个点（最多 64 KiB），不扫描或自动导入历史记录。预览会把所选文件发给 Ear 校验，但不保存。</p>
        <details><summary>查看 JSON 格式示例</summary>
          <pre><code>{"points":[{"sampled_at":"2026-01-01T12:00:00Z","latitude":0,"longitude":0}]}</code></pre>
        </details>
        <label for="module-gps-file">GPS 文件（.json，时间须明确包含时区）</label>
        <input id="module-gps-file" type="file" accept=".json,application/json" aria-describedby="module-gps-help" required>
        <button type="submit">校验并预览</button>
      </fieldset>
    </form>
    <section id="module-gps-preview" class="module-preview" aria-labelledby="module-gps-preview-heading" hidden>
      <h3 id="module-gps-preview-heading">GPS 预览（尚未保存）</h3>
      <div id="module-gps-points"></div>
      <label class="module-check"><input id="module-gps-confirm" type="checkbox"> 我已核对并选择上传此批 GPS 点</label>
      <button id="module-gps-submit" type="button" disabled>确认上传 GPS</button>
    </section>`;
  const validReceipt = row => isId(row?.id) && ['accepted','processed'].includes(row.state) &&
    Number.isInteger(row.point_count) && row.point_count >= 1 && row.point_count <= GPS_LIMIT;

  function mount(ctx) {
    const {el, route, signal, request, navigate} = ctx;
    const {$, status, listStatus, detail, upload, refresh, list, active, receiptItem} = ui.uploadPanels(ctx,label,'批次',formMarkup);
    const form = $('module-gps-form'), fileInput = $('module-gps-file');
    const preview = $('module-gps-preview'), confirm = $('module-gps-confirm'), send = $('module-gps-submit');
    let enabled, loading = false, busy = false, selected = null;
    const {receipt, invalidReceipt} = route;
    const canWrite = () => enabled === true && !receipt && !invalidReceipt;
    function paint() {
      upload.hidden = form.hidden = !canWrite();
      $('module-gps-fields').disabled = !canWrite() || busy;
      preview.hidden = !canWrite() || !selected;
      confirm.disabled = !canWrite() || busy;
      send.disabled = confirm.disabled || !selected || !confirm.checked;
      refresh.disabled = loading || busy;
    }
    function wipePreview() {
      selected = null; confirm.checked = false;
      $('module-gps-points').replaceChildren(); paint();
    }
    function points(box, data, details) {
      const list = el('ol', 'module-points');
      for (const row of data.points) {
        const item = el('li');
        const time = el('time', null, row.sampled_at); time.dateTime = row.sampled_at;
        item.append(time, el('div', 'subtle', `纬度 ${row.latitude} · 经度 ${row.longitude}`));
        if (details) item.append(el('div', null, row.place_label ?? '未知地点'));
        list.append(item);
      }
      box.replaceChildren(el('p', 'subtle', `${data.point_count} 个 GPS 点 · 采样时间（UTC）`), list);
    }
    async function load() {
      if (!active() || loading || busy) return;
      loading = true; enabled = undefined; wipePreview();
      listStatus.textContent = '正在读取上传记录…';
      list.replaceChildren(); detail.replaceChildren();
      status.textContent = invalidReceipt ? '记录编号无效。' : '正在读取…';
      try {
        const data = await request(endpoint,signal);
        if (!active()) return;
        if (!Array.isArray(data?.items) || data.items.length > 250 || !data.items.every(validReceipt) ||
            new Set(data.items.map(row => row.id)).size !== data.items.length || typeof data.enabled !== 'boolean') throw Error();
        enabled = data.enabled;
        listStatus.textContent = data.items.length ? `近期记录：${data.items.length} 项。` : '暂无上传记录。';
        list.replaceChildren(...data.items.map(row => receiptItem(row.id,`批次 · ${row.id.slice(-8)}`,
          `${locationState(row.state)} · ${row.point_count} 点`,row.received_at ?? row.created_at)));
      } catch (error) {
        if (active()) listStatus.textContent = errorText(error);
      }
      try {
        if (!active() || invalidReceipt) return;
        if (!receipt) {
          status.textContent = enabled ? '选择文件并预览，核对后再确认上传。' : '当前不可上传。已有记录仍可在左栏查看。';
          return;
        }
        const row = await request(`${endpoint}/${receipt}`,signal);
        if (!active()) return;
        if (!validReceipt(row) || row.id !== receipt || !validPoints(row,true)) throw Error();
        const box = el('div'); points(box,row,true);
        detail.replaceChildren(el('p',null,locationState(row.state)),el('p','subtle',`批次编号：${row.id}`),box);
        status.textContent = '';
      } catch (error) {
        if (active()) status.textContent = errorText(error);
      } finally {
        loading = false; if (active()) paint();
      }
    }
    function writeError(error, uncertain) {
      if ([401,403,404].includes(error.status)) return errorText(error);
      if (error.status === 413) return '所选文件超过此部署的大小上限。';
      if (error.status === 415) return '不支持所选文件格式。';
      if (error.status === 422) return '文件数据、格式或确认信息不符合要求。';
      if (error.status === 409) return '提交与已有记录冲突，请核对文件及采样时间。';
      if (error.status === 429) return '已有上传正在接收，请稍后手动重试。';
      return uncertain ? '未能确认收件。请先刷新并核对已有记录；页面不会自动重试。' : '无法预览，未提交 GPS 点。';
    }
    async function write(path, options, success, sending, uncertain) {
      busy = true; paint(); status.textContent = sending;
      try {
        const data = await request(path,signal,options);
        if (active()) success(data);
      } catch (error) {
        if (active()) status.textContent = writeError(error,uncertain);
      } finally {
        busy = false; if (active()) paint();
      }
    }
    refresh.addEventListener('click',load);
    fileInput.addEventListener('change',wipePreview);
    confirm.addEventListener('change',paint);
    form.addEventListener('submit',e => {
      e.preventDefault();
      if (!active() || busy || !canWrite()) return;
      wipePreview();
      const file = fileInput.files[0];
      if (!/\.json$/i.test(file?.name ?? '') || !file.size || file.size > 65536) {
        status.textContent = '请选择非空的 JSON 文件，大小不得超过 64 KiB。'; return;
      }
      // Preview and submit the same immutable File, preserving duplicate keys for server validation.
      void write(endpoint + '/preview',{body:file,headers:{'Content-Type':'application/json'}},data => {
        if (fileInput.files[0] !== file || !validPoints(data,false)) throw Error();
        selected = {file,count:data.point_count};
        points($('module-gps-points'),data,false);
        status.textContent = `已预览 ${data.point_count} 个点，尚未保存。请核对后确认。`;
      },'正在校验所选 GPS 文件…',false);
    });
    send.addEventListener('click',() => {
      if (!active() || busy || !canWrite() || !confirm.checked || !selected || selected.file !== fileInput.files[0]) return;
      const {file,count} = selected;
      confirm.checked = false;
      void write(endpoint,{body:file,headers:{'Content-Type':'application/json','X-Location-Upload-Confirm':'true'}},row => {
        if (!validReceipt(row) || row.point_count !== count) throw Error();
        navigate(row.id,'GPS 批次已收件。');
      },'正在提交所选 GPS 点…',true);
    });
    return load();
  }
  return {label, icon, allows, mount, validPoints};
});
