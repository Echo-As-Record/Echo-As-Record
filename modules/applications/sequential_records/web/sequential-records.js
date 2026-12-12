/* Chronological reader with versioned, plain-text transcript corrections. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) {
    module.exports = factory(require('../../../core/api/src/ear_api/static/workspace.js'), require('../../../core/api/src/ear_api/static/web-reader.js'));
  } else {
    const {icon, allows, mount} = factory(root.EarWorkspace, root.EarWebReader);
    root.EarWebModules.register('sequential-records', {icon, allows, mount});
  }
})(typeof window !== 'undefined' ? window : globalThis, function (workspace, shared) {
  'use strict';
  const {core} = workspace;
  const {one, dateQuery, dateParams, selectedDate, validSpan, chronological, pageCursor, invalid,
    allowsGet, allowsCoverage, createGateway, createReader, mountCalendar} = shared;
  const EVENT_PAGE_SIZE = 16;
  const AUDIO_TIMELINE_TYPES = ['audio_ref','transcript_segment'];
  const CHAT_EVENTS = ['chat_session','chat_message','chat_attachment'];
  const SOURCE_LABELS = {'legacy-ear':'旧 Ear 导入','native-ear':'新 Ear 采集',librechat:'LibreChat',other:'其他 / 来源未确认'};
  const EVENT_FILTERS = ['all','legacy-ear','librechat'];
  const icon = `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7">
    <path d="M6 7.5v9m6-10h8m-8 5.5h6m-6 5.5h8"/><circle cx="6" cy="5.5" r="2"/><circle cx="6" cy="18.5" r="2"/>
  </svg>`;
  const EVENT_LABELS = {audio_ref:'录音', transcript_segment:'语音转写', chat_session:'会话', chat_message:'消息', chat_attachment:'附件'};
  function streamQuery(query) {
    const source = one(query, 'source');
    return {...dateQuery(query), source:EVENT_FILTERS.includes(source) ? source : 'all'};
  }
  function streamParams(target) {
    const query = dateParams(target);
    if (EVENT_FILTERS.includes(target.source) && target.source !== 'all') query.set('source', target.source);
    return query;
  }
  const TRANSCRIPT = '/v1/records/transcript_segment/';
  const HISTORY_LIMIT = 10;
  function allows(method, path) {
    if (typeof path !== 'string') return false;
    if (path.startsWith(TRANSCRIPT)) {
      const id = path.slice(TRANSCRIPT.length, TRANSCRIPT.length + 36);
      if (!core.isId(id)) return false;
      const tail = path.slice(TRANSCRIPT.length + id.length);
      if (method === 'PATCH') return tail === '/text';
      if (method !== 'GET') return false;
      if (!tail) return true;
      const cursor = Number(new URLSearchParams(tail.split('?')[1]).get('after_version'));
      return Number.isSafeInteger(cursor) && cursor >= 0 && tail === historyPath(cursor);
    }
    if (allowsCoverage(method, path)) return true;
    if (!allowsGet(method, path, '/v1/source-timeline', ['start', 'end', 'source', 'kind', 'limit', 'cursor'],
      ['start', 'end', 'source', 'kind', 'limit'])) return false;
    const query = new URLSearchParams(path.split('?')[1]);
    const source = query.get('source'), kind = query.get('kind');
    return EVENT_FILTERS.includes(source) && (CHAT_EVENTS.includes(kind) ? source !== 'legacy-ear'
      : AUDIO_TIMELINE_TYPES.includes(kind) && source !== 'librechat');
  }
  function streamKinds(source, chatEnabled) {
    const kinds = source === 'librechat' ? [] : [...AUDIO_TIMELINE_TYPES];
    if (chatEnabled && source !== 'legacy-ear') kinds.push(...CHAT_EVENTS);
    return kinds;
  }
  function validEvent(row, kind, filter) {
    return core.isObj(row) && core.isId(row.id) && row.kind === kind && validSpan(row) &&
      Object.prototype.hasOwnProperty.call(SOURCE_LABELS, row.source) &&
      (CHAT_EVENTS.includes(kind) ? row.source === 'librechat' : row.source !== 'librechat') &&
      (filter === 'all' || row.source === filter) && typeof row.title === 'string' && row.title.length <= 480 &&
      typeof row.text === 'string' && row.text.length <= 4000 && typeof row.truncated === 'boolean' &&
      [null,'user','assistant'].includes(row.role);
  }

  function historyPath(after) {
    return `/history?after_version=${after}&limit=${HISTORY_LIMIT}`;
  }
  function transcriptPanel(ctx, gateway, id, preview) {
    const {el, button, signal, request} = ctx;
    const path = TRANSCRIPT + id;
    const panel = el('div', 'event-text policy-field');
    const editor = el('div'), versions = el('div'), notice = el('span', 'subtle');
    notice.setAttribute('role', 'status');
    const edit = button('编辑文字', () => loadEditor(), 'inline-retry');
    const history = button('查看历史', toggleHistory, 'inline-retry');
    history.setAttribute('aria-expanded', 'false');
    panel.append(edit, ' ', history, ' ', notice, editor, versions);
    let historyPage = null;

    function validRecord(record) {
      return record?.id === id && record.data_type === 'transcript_segment' &&
        Number.isSafeInteger(record.version) && record.version > 0 &&
        typeof record.payload?.text === 'string' && !record.truncated && !record.payload.text_truncated;
    }
    function closeHistory() {
      historyPage = null;
      history.textContent = '查看历史';
      history.setAttribute('aria-expanded', 'false');
      versions.replaceChildren();
    }
    function toggleHistory() {
      if (historyPage) return closeHistory();
      history.textContent = '收起历史';
      history.setAttribute('aria-expanded', 'true');
      const list = el('ol');
      const more = button('加载更多版本', () => loadPage(), 'inline-retry');
      const progress = el('span', 'subtle'); progress.setAttribute('role', 'status');
      versions.append(list, more, progress);
      historyPage = list;
      let after = 0;
      async function loadPage() {
        if (signal.aborted || more.disabled || historyPage !== list) return;
        more.disabled = true; progress.textContent = '正在读取历史…';
        const {ok, data} = await gateway.get(path + historyPath(after));
        if (signal.aborted || historyPage !== list) return;
        const items = data?.items, next = data?.next_after_version;
        if (!ok || !Array.isArray(items) || items.length > HISTORY_LIMIT ||
            !items.every((r, i) => validRecord(r) && r.version === after + i + 1) ||
            (next !== null && (!items.length || next !== after + items.length))) {
          progress.textContent = '无法读取完整历史。';
          more.disabled = false; more.textContent = '重试读取'; return;
        }
        for (const r of items) {
          const item = el('li');
          item.append(el('strong', '', `版本 ${r.version}`), el('p', '', r.payload.text));
          list.append(item);
        }
        progress.textContent = next === null ? '已显示全部版本。' : '';
        if (next === null) more.remove();
        else { after = next; more.disabled = false; more.textContent = '加载更多版本'; }
      }
      return loadPage();
    }

    async function loadEditor() {
      if (edit.disabled || signal.aborted) return;
      edit.disabled = true; notice.textContent = '正在读取完整转写…';
      // The timeline is only an excerpt. Never use it as a fallback edit buffer.
      const result = await gateway.get(path);
      if (signal.aborted) return;
      if (!result.ok || !validRecord(result.data)) {
        notice.textContent = '未取得完整转写，无法编辑。'; edit.disabled = false; return;
      }
      let base = result.data;
      const draft = el('textarea'); draft.rows = 5; draft.value = base.payload.text;
      draft.setAttribute('aria-label', '转写文字');
      const compare = el('div');
      const save = button('保存', submit);
      const cancel = button('取消编辑', () => closeEditor(''), 'inline-retry');
      editor.append(draft, save, ' ', cancel, compare);
      notice.textContent = `正在编辑版本 ${base.version}`;
      draft.focus();
      function closeEditor(message) {
        editor.replaceChildren(); notice.textContent = message;
        edit.disabled = false; edit.focus();
      }
      async function reconcile() {
        const current = await gateway.get(path);
        if (signal.aborted || !editor.contains(draft)) return;
        if (!current.ok || !validRecord(current.data) || current.data.version <= base.version) {
          compare.replaceChildren(button('重新读取最新版本', reconcile, 'inline-retry'));
          return;
        }
        const latest = current.data;
        preview.textContent = latest.payload.text;
        compare.replaceChildren(el('strong', '', `服务器版本 ${latest.version}`),
          el('p', '', latest.payload.text), button('保留草稿，基于此版本继续编辑', () => {
            base = latest; compare.replaceChildren(); save.disabled = false;
            notice.textContent = `请核对草稿后再保存，当前基于版本 ${base.version}。`;
            draft.focus();
          }));
      }
      async function submit() {
        if (signal.aborted || save.disabled || !editor.contains(draft)) return;
        const text = draft.value;
        if (!text.trim() || Array.from(text).length > 8192) {
          notice.textContent = '文字不能为空或超过 8192 个字符。'; return;
        }
        save.disabled = cancel.disabled = draft.readOnly = true;
        notice.textContent = '正在保存…';
        try {
          const data = await request(path + '/text', signal, {method:'PATCH',
            headers:{'Content-Type':'application/json'}, body:JSON.stringify({expected_version:base.version, text})});
          if (signal.aborted) return;
          if (data?.id !== id || !Number.isSafeInteger(data.version) || data.version < base.version ||
              data.text !== text) throw Error('Invalid transcript result');
          preview.textContent = data.text; closeHistory();
          closeEditor(`已保存版本 ${data.version}。`);
        } catch (error) {
          if (signal.aborted) return;
          cancel.disabled = draft.readOnly = false;
          if (error?.status === 409) {
            closeHistory(); notice.textContent = '版本冲突，草稿已保留，请对照最新文字。';
            return reconcile();
          }
          save.disabled = false; notice.textContent = '未能确认保存结果，草稿已保留。';
        }
      }
    }
    return panel;
  }

  function mount(ctx) {
    const {signal, viewport, el, navigateQuery, collapseSidebar} = ctx;
    const route = streamQuery(ctx.route.query), chatEnabled = ctx.session?.chat_evidence_read === true;
    const gateway = createGateway(ctx);
    const ui = createReader(ctx, 'feed web-reader-feed sequential-feed');
    const {doc, zone, p, status, retry, errText, clockSpan, markdown} = ui;
    const day = selectedDate(route, ui.today()), source = route.source;
    const filters = el('div', 'source-filters'), label = el('label', '', '渠道来源'), select = el('select');
    select.id = 'sequential-records-source'; label.htmlFor = select.id;
    for (const value of EVENT_FILTERS) {
      const option = el('option', '', value === 'all' ? '全部来源' : SOURCE_LABELS[value]);
      option.value = value; option.disabled = value === 'librechat' && !chatEnabled;
      select.append(option);
    }
    select.value = source;
    filters.append(label, select);
    ui.on(select, 'change', () => {
      const value = select.value;
      if (!EVENT_FILTERS.includes(value) || (value === 'librechat' && !chatEnabled) || value === source) return;
      collapseSidebar();
      navigateQuery(streamParams({date:day, source:value}), {focus:true});
    });
    mountCalendar(ctx, ui, gateway, {prefix:'sequential-records', title:'时序记录', day,
      params:target => streamParams({...target, source}), filters});

    const range = core.dayBounds(day, zone), kinds = streamKinds(source, chatEnabled);
    const list = el('div', 'timeline-list event-list'), message = el('div', 'daily-state');
    const v = {day, source, range, list, message, streams:kinds.map(kind => ({kind, cursor:null, buffer:[], seen:new Set(), done:false})),
      seen:new Set(), unavailable:new Set(), done:!kinds.length, disabled:!kinds.length, busy:false, error:null};
    ui.content.replaceChildren(list, message);
    viewport.scrollTop = 0;
    const queueEventLoad = ui.frame(() => {
      if (!ui.visible() || !v.range || v.busy || v.done || v.error) return;
      if (viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop <= 96) void loadEvents(v);
    });
    ui.on(viewport, 'scroll', queueEventLoad, {passive:true});
    ui.watchViewport(queueEventLoad);
    if (!range) message.append(status('无法换算当天时间。', 'warning'));
    else { paintEventState(v); void loadEvents(v); }

    function eventCard(row) {
      const pane = el('article', 'feed-activity source-event');
      pane.dataset.source = row.source;
      pane.dataset.kind = row.kind;
      const head = el('header', 'reading-head event-head');
      const marker = el('span', 'axis-marker'), stamp = core.formatClock(row.start, zone, false);
      const time = el('time', '', stamp.slice(11)); time.dateTime = row.start; marker.append(time);
      const title = row.title ? `${EVENT_LABELS[row.kind]} · ${row.title}` : row.kind === 'chat_message' && row.role
        ? (row.role === 'user' ? '用户消息' : '助手消息') : EVENT_LABELS[row.kind];
      head.append(marker, el('h3', '', title));
      const meta = el('span', 'event-meta'); meta.append(el('span', 'event-source', SOURCE_LABELS[row.source]));
      if (row.start !== row.end) meta.append(` · ${clockSpan(row)}`);
      if (core.dateOf(row.start, zone) !== day) meta.append(` · 始于 ${stamp.slice(0,10)}`);
      head.append(meta); pane.append(head);
      if (row.text || row.truncated || row.kind === 'transcript_segment') {
        const renderMd = row.kind === 'chat_message' && row.source === 'librechat';
        const text = renderMd ? el('div', 'event-text event-markdown') : p(row.text, 'event-text');
        if (renderMd && row.text) text.append(markdown(row.text, '部分内容因排版限制未显示。'));
        if (row.truncated) text.append(row.text ? ' ' : '', el('span', 'event-cut', '（仅显示摘录）'));
        pane.append(text);
        if (row.kind === 'transcript_segment') pane.append(transcriptPanel(ctx, gateway, row.id, text));
      }
      return pane;
    }
    function paintEventState(v) {
      const message = v.message, restore = message.contains(doc.activeElement);
      message.replaceChildren();
      if (v.unavailable.size) message.append(status(`部分事件类型不可读取：${[...v.unavailable].map(kind => EVENT_LABELS[kind]).join('、')}。`));
      if (v.busy) message.append(status('正在读取时间线…'));
      else if (v.error) retry(message, `读取时间线失败：${errText(v.error)}`, () => loadEvents(v));
      else if (v.done && !v.list.firstChild && !v.unavailable.size) message.append(status(v.disabled ? '当前实例未启用 LibreChat 浏览。' : '当天没有符合条件的事件。'));
      if (restore) (message.querySelector('button') || viewport).focus({preventScroll:true});
    }
    async function fillStream(v, stream) {
      if (stream.buffer.length || stream.done) return null;
      const query = new URLSearchParams({...v.range, source:v.source, kind:stream.kind, limit:String(EVENT_PAGE_SIZE)});
      if (stream.cursor) query.set('cursor', stream.cursor);
      const result = await gateway.get('/v1/source-timeline?' + query);
      if (signal.aborted) return null;
      if (result.error?.kind === 'forbidden') {
        stream.done = true; v.unavailable.add(stream.kind); return null;
      }
      if (!result.ok) return result.error || invalid;
      const data = result.data;
      if (!core.isObj(data) || !Array.isArray(data.items) || data.items.length > EVENT_PAGE_SIZE ||
          (data.next_cursor !== null && !core.validCursor(data.next_cursor)) ||
          data.items.some(row => !validEvent(row, stream.kind, v.source)) ||
          !pageCursor(stream.seen, data.next_cursor)) return invalid;
      stream.cursor = data.next_cursor; stream.done = stream.cursor === null;
      stream.buffer.push(...data.items.sort(chronological));
      return null;
    }
    async function loadEvents(v) {
      if (signal.aborted || v.busy || v.done || !v.range) return;
      v.busy = true; v.error = null; paintEventState(v);
      let shown = 0, rounds = 0;
      while (shown < 24 && !signal.aborted) {
        const needed = v.streams.filter(s => !s.done && !s.buffer.length);
        if (needed.length) {
          if (rounds++ >= 3) break;
          const errors = await Promise.all(needed.map(s => fillStream(v, s)));
          if (signal.aborted) return;
          v.error = errors.find(Boolean) || null;
          if (v.error) break;
          // A filtered storage page may be empty before the end. Do not emit another
          // stream's later rows until every stream has a head or is exhausted.
          if (v.streams.some(s => !s.done && !s.buffer.length)) continue;
        }
        const next = v.streams.filter(s => s.buffer.length).sort((a,b) => chronological(a.buffer[0],b.buffer[0]))[0];
        if (!next) { v.done = true; break; }
        const row = next.buffer.shift();
        if (!v.seen.has(row.id)) { v.seen.add(row.id); v.list.append(eventCard(row)); ++shown; }
      }
      if (signal.aborted) return;
      v.done ||= v.streams.every(s => s.done && !s.buffer.length);
      v.busy = false; paintEventState(v);
      // The viewport may still have room, including after a batch of filtered-out pages.
      queueEventLoad();
    }
  }

  return {icon, allows, mount, streamQuery, streamParams, streamKinds, validEvent, transcriptPanel};
});
