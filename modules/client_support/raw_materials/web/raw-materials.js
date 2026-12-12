/* Read-only receipt metadata. Credentials, view discovery and session teardown belong to the host. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) {
    module.exports = factory(require('../../../core/api/src/ear_api/static/module-ui.js'));
  } else {
    const {allows, mount} = factory(root.EarModuleUI);
    root.EarWebModules.register('raw-materials', {allows, mount});
  }
})(typeof window !== 'undefined' ? window : globalThis, function (ui) {
  'use strict';
  const endpoint = '/v1/raw-materials';
  const kinds = new Map([['recording_audio', '录音'], ['recording_context', '录音上下文（Context）']]);
  const formats = new Map([['audio/mp4', 'M4A'], ['audio/wav', 'WAV'], ['application/gzip', 'JSONL（gzip 压缩）']]);
  const states = new Map([['accepted', '已接收'], ['dispatched', '已分派'], ['rejected', '已拒绝']]);
  const cursor = value => Number.isSafeInteger(value) && value > 0;
  function allows(method, path) {
    if (method !== 'GET' || typeof path !== 'string') return false;
    if (path === endpoint) return true;
    const match = /^\/v1\/raw-materials\?before=([1-9][0-9]{0,15})$/.exec(path);
    return !!match && cursor(Number(match[1]));
  }
  function checkedPage(page, before, seen) {
    const next = page?.next_before;
    if (!Array.isArray(page?.items) || page.items.length > 25 || (next !== null &&
        (!cursor(next) || (before !== null && next >= before) || !page.items.length))) throw Error();
    const unique = new Set();
    for (const row of page.items) {
      if (!ui.validCursor(row?.id) || unique.has(row.id) || seen.has(row.id) ||
          typeof row.kind !== 'string' || !/^[a-z][a-z0-9_]{0,47}$/.test(row.kind) ||
          typeof row.media_type !== 'string' || !/^[a-z0-9][a-z0-9.+_-]{0,63}\/[a-z0-9][a-z0-9.+_-]{0,63}$/.test(row.media_type) ||
          ui.utc(row.captured_at) === null || (row.ended_at !== null && ui.utc(row.ended_at) === null) ||
          !Number.isSafeInteger(row.size) || row.size <= 0 || !states.has(row.state)) throw Error();
      unique.add(row.id);
    }
    return next;
  }
  function stateText(row) {
    if (row.kind === 'recording_context' && row.state === 'dispatched') return '已归档';
    if (row.kind === 'recording_audio' && row.state === 'accepted') return '已接收 · 非转写结果';
    return states.get(row.state);
  }
  function mount({request, signal, el, button, sidebar, reader, viewport, collapseSidebar}) {
    const seen = new Set();
    let next = null, busy = false;
    const local = new Intl.DateTimeFormat('zh-CN', {dateStyle:'medium', timeStyle:'medium', hourCycle:'h23'});
    const bytes = new Intl.NumberFormat('zh-CN');
    const summary = el('div', 'list-head module-list-head raw-summary');
    const count = el('p', 'subtle');
    summary.append(el('h2', null, '收件记录'), count,
      button('回到列表顶部', () => { collapseSidebar(); viewport.scrollTop = 0; viewport.focus(); }),
      el('p', 'subtle', '这里只显示本账号的收件信息，不展示文件内容。收到录音不代表已完成转写。'));
    sidebar.replaceChildren(summary);
    const panel = el('div','raw-materials'), header = el('header');
    const title = el('h2', null, '收件记录'); title.id = 'results-module-heading';
    const refresh = button('刷新', () => load(false)); refresh.id = 'raw-materials-refresh';
    const older = button('加载更早', () => load(true)); older.id = 'raw-materials-older';
    const list = el('ol'); list.setAttribute('aria-label','收件记录列表');
    const status = el('p','subtle'); status.setAttribute('role','status');
    header.append(title,refresh);
    panel.append(header, el('p','subtle', '多端同步收到的材料，按接收顺序从新到旧排列。采集时间按本地时区显示。'), list, status, older);
    reader.replaceChildren(panel);

    function card(row) {
      const item = el('li'), head = el('div','raw-head');
      head.append(el('h3',null,kinds.get(row.kind) ?? row.kind),el('span','raw-state',stateText(row)));
      const details = el('dl');
      function field(label, value) { details.append(el('dt',null,label),el('dd',null,value)); }
      const time = value => local.format(ui.utc(value));
      field('采集时间', time(row.captured_at) + (row.ended_at ? ' 至 ' + time(row.ended_at) : ''));
      field('文件', `${formats.get(row.media_type) ?? row.media_type} · ${bytes.format(row.size)} 字节`);
      field('回执 ID', row.id);
      item.append(head, details);
      return item;
    }
    function clear() {
      seen.clear(); next = null; list.replaceChildren(); count.textContent = ''; older.hidden = true;
    }
    async function load(append) {
      if (busy || signal.aborted || (append && next === null)) return;
      busy = refresh.disabled = older.disabled = true;
      if (!append) { clear(); viewport.scrollTop = 0; }
      status.textContent = append ? '正在读取更早的收件记录…' : '正在读取收件记录…';
      try {
        const page = await request(next === null ? endpoint : `${endpoint}?before=${next}`);
        if (signal.aborted) return;
        const following = checkedPage(page, next, seen);
        const items = page.items.map(card);
        list.append(...items);
        for (const row of page.items) seen.add(row.id);
        next = following;
        count.textContent = `已显示 ${seen.size} 条收件记录`;
        status.textContent = !seen.size ? '尚未收到原材料。' : next === null ? '已显示全部收件记录。' : count.textContent;
      } catch (error) {
        if (signal.aborted) return;
        if ([401,403,404].includes(error?.status)) { clear(); status.textContent = ui.errorText(error); }
        else status.textContent = append ? '读取失败，请再次点击「加载更早」。' : '暂时无法读取收件记录，请确认多端同步正在运行后刷新重试。';
      } finally {
        if (!signal.aborted) {
          older.hidden = next === null;
          busy = refresh.disabled = older.disabled = false;
        }
      }
    }
    signal.addEventListener('abort', clear, {once:true});
    void load(false);
  }
  return {allows, mount, checkedPage, stateText};
});