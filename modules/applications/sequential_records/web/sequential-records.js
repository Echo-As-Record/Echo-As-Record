/* Chronological reader with versioned, plain-text transcript corrections. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) {
    module.exports = factory(require('../../../core/api/src/ear_api/static/workspace.js'), require('../../../core/api/src/ear_api/static/web-reader.js'), require('../../../core/api/src/ear_api/static/module-ui.js'));
  } else {
    const {icon, allows, mount} = factory(root.EarWorkspace, root.EarWebReader, root.EarModuleUI);
    root.EarWebModules.register('sequential-records', {icon, allows, mount});
  }
})(typeof window !== 'undefined' ? window : globalThis, function (workspace, shared, host) {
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
    if (path.startsWith('/v1/materials')) return host?.materialRequest?.(method, path) === true;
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

  const MATERIALS = '/v1/materials';
  function recordingQuery(day, zone, source, before) {
    const query = new URLSearchParams({kind:'recording_audio'});
    if (day) {
      const range = core.dayBounds(day, zone);
      if (!range) return null;
      query.set('since', range.start); query.set('until', range.end);
    }
    if (source) query.set('source', source);
    if (before) query.set('before', before);
    const path = MATERIALS + '?' + query;
    return allows('GET', path) ? path : null;
  }
  function deviceName(source) {
    return (source.startsWith('desktop:') ? '电脑 · ' : '手机 · ') + source.split(':')[1];
  }
  function recordingPage(data, source, day, zone, seen) {
    const items = data?.items, next = data?.next_before;
    if (!Array.isArray(items) || items.length > 25 || items.some(row =>
      !host.receiptId(row?.id) || seen.has(row.id) || row.kind !== 'recording_audio' || row.version !== 1 ||
      !host.deviceSource(row.source) || (source && row.source !== source) || !['accepted','dispatched'].includes(row.state) ||
      !Number.isSafeInteger(row.size) || row.size < 1 || typeof row.media_type !== 'string' ||
      core.parseUtc(row.captured_at) === null || (day && core.dateOf(row.captured_at, zone) !== day) ||
      (row.ended_at !== null && !(validSpan({start:row.captured_at, end:row.ended_at}))))) return false;
    return new Set(items.map(r => r.id)).size === items.length &&
      (next === null || (host.receiptId(next) && next === items.at(-1)?.id));
  }
  function processingText(data, id) {
    if (data?.id !== id || !['accepted','dispatched'].includes(data.state)) return null;
    if (data.job === null) return data.state === 'accepted' ? '等待交接' : '已保存，暂无处理任务';
    const states = new Map(Object.entries({queued:'排队中', processing:'处理中', committing:'正在保存',
      succeeded:'已完成', failed:'失败', blocked:'待核验'}));
    const job = data.job;
    if (!states.has(job?.state)) return null;
    if (!job.processors?.length) return '录音任务：' + states.get(job.state);
    if (!Array.isArray(job.processors) || job.processors.length > 2) return null;
    const phases = new Map();
    for (const task of job.processors) {
      if (!['speech','ambient'].includes(task?.phase) || phases.has(task.phase) || !states.has(task.state)) return null;
      phases.set(task.phase, states.get(task.state));
    }
    return `转写：${phases.get('speech') || '未安排'} · 环境音：${phases.get('ambient') || '未安排'}`;
  }
  function recordingPlayer(ctx) {
    const {win, signal, request, el} = ctx;
    let current = null;
    function close(id) {
      if (!current || (id && current.id !== id)) return;
      const previous = current; current = null;
      previous.controller.abort();
      if (previous.url) {
        previous.audio.pause(); previous.audio.removeAttribute('src'); previous.audio.load();
        win.URL.revokeObjectURL(previous.url);
      }
      previous.slot.replaceChildren();
    }
    signal.addEventListener('abort', () => close(), {once:true});
    async function open(row, slot) {
      if (signal.aborted || row.size > host.MAX_AUDIO) return;
      close();
      const player = {id:row.id, slot, controller:new win.AbortController()}; current = player;
      slot.replaceChildren(el('p','subtle','正在读取录音…'));
      try {
        const blob = await request(`${MATERIALS}/${row.id}/content`, player.controller.signal, {timeout:120000});
        if (current !== player || signal.aborted) return;
        if (blob.size !== row.size || blob.type !== row.media_type) throw Error('Recording mismatch');
        const audio = player.audio = el('audio'); audio.controls = true;
        audio.setAttribute('aria-label', '设备录音播放');
        audio.src = player.url = win.URL.createObjectURL(blob);
        slot.replaceChildren(audio, ctx.button('关闭播放器', () => close(row.id), 'inline-retry'));
        // Some browsers require a second gesture after an asynchronous download.
        await audio.play().catch(() => {});
      } catch (_) {
        if (current !== player || signal.aborted) return;
        close(); slot.replaceChildren(el('p', 'warning', '无法播放，请确认原件仍可用后重试。'));
      }
    }
    return {open, close};
  }
  function recordingDetails(ctx, ui, gateway, row, box) {
    const {el, button, signal} = ctx, base = `${MATERIALS}/${row.id}`;
    const phase = ui.status('正在读取处理状态…'), results = el('div');
    box.replaceChildren(phase, results);
    const active = () => !signal.aborted && box.contains(phase);
    async function load() {
      const {data} = await gateway.get(base + '/processing');
      if (!active()) return;
      phase.textContent = processingText(data, row.id) || '暂时无法读取处理状态。';
      if (data?.id !== row.id || data.job?.state !== 'succeeded') return;
      const page = await gateway.get(base + '/records');
      if (!active()) return;
      const recording = page.data?.recording;
      if (!page.ok || !core.isId(recording?.id) || !validSpan(recording)) {
        results.append(ui.status('暂无可读取的关联记录。')); return;
      }
      for (const [part, label] of [['transcript','语音转写'], ['ambient','环境音']]) {
        const list = el('div'), progress = ui.status(''), seen = new Set();
        let cursor = null;
        const more = button('更多' + label, async () => {
          if (!active() || more.disabled || !cursor) return;
          more.disabled = true;
          const reply = await gateway.get(base + '/records?' + new URLSearchParams({part,cursor}));
          if (!active()) return;
          if (!reply.ok || reply.data?.recording?.id !== recording.id) {
            progress.textContent = '读取失败，可重试。'; more.disabled = false; return;
          }
          append(reply.data[part]);
        }, 'inline-retry');
        function append(section) {
          const items = section?.items, next = section?.next_cursor;
          if (!Array.isArray(items) || items.length > 100 || items.some(item => !core.isId(item?.id) ||
              !validSpan(item) || typeof (part === 'ambient' ? item.label : item.text) !== 'string') ||
              (next !== null && !host.validCursor(next)) || !pageCursor(seen, next)) {
            progress.textContent = '关联记录不完整，请重新查看。'; more.hidden = true; return;
          }
          for (const item of items) {
            const text = part === 'ambient' ? item.label : item.text;
            list.append(ui.p(ui.clockSpan(item), 'event-meta'), ui.p(text, 'event-text'));
          }
          cursor = next; more.hidden = !cursor; more.disabled = false;
          progress.textContent = !list.firstChild && !cursor ? '暂无结果' : '';
        }
        results.append(el('h4','',label), list, more, progress); append(page.data[part]);
      }
    }
    return load();
  }
  function mountRecordings(ctx, ui, gateway) {
    const {el, button, sidebar, signal, navigateQuery, collapseSidebar, request, win} = ctx;
    const day = dateQuery(ctx.route.query).date, candidate = one(ctx.route.query, 'device');
    const source = host.deviceSource(candidate) ? candidate : null;
    const player = recordingPlayer(ctx), seen = new Set(), devices = new Set();
    const filters = el('div','source-filters'), date = el('input'), device = el('select');
    date.type = 'date'; date.value = day || ''; date.min = '1900-01-01'; date.max = '9999-12-26';
    date.id = 'recordings-day'; device.id = 'recordings-device';
    const dayLabel = el('label','','录音日期（当地时间）'), deviceLabel = el('label','','设备（已加载）');
    dayLabel.htmlFor = date.id; deviceLabel.htmlFor = device.id;
    function addDevice(value) {
      if (devices.has(value)) return;
      devices.add(value);
      const option = el('option','',value ? deviceName(value) : '所有设备');
      option.value = value; device.append(option);
    }
    addDevice(''); if (source) addDevice(source); device.value = source || '';
    function go(params) { collapseSidebar(); navigateQuery(params, {focus:true}); }
    function apply() {
      const params = dateParams({date:date.value}); params.set('panel','recordings');
      if (device.value) params.set('device', device.value);
      go(params);
    }
    filters.append(dayLabel,date,deviceLabel,device,button('应用筛选', apply),
      button('清除筛选', () => go(new URLSearchParams({panel:'recordings'}))),
      button('返回时间线', () => go(dateParams({date:day}))));
    const title = el('h2','','设备录音'); title.id = 'results-module-list-heading';
    const head = el('div','list-head'); head.append(title); sidebar.replaceChildren(head, filters);
    ui.heading.textContent = day ? ui.dayName(day) : '设备录音';
    const list = el('div','event-list'), message = ui.status(''), more = button('加载更多录音', load);
    ui.content.replaceChildren(list, message, more); ctx.viewport.scrollTop = 0;
    let before = null, busy = false;
    function card(row) {
      const pane = el('article','feed-activity source-event'), controls = el('div','policy-field');
      const slot = el('div'), details = el('div'), notice = ui.status('');
      const stamp = core.formatClock(row.captured_at, ui.zone, false);
      const seconds = row.ended_at ? Math.round((Date.parse(row.ended_at) - Date.parse(row.captured_at)) / 1000) : null;
      const duration = seconds === null ? '时长未知' : `${Math.floor(seconds/60)} 分 ${seconds%60} 秒`;
      pane.append(el('h3','',stamp), ui.p(`${deviceName(row.source)} · ${duration} · ${(row.size / 1048576).toFixed(2)} MiB`, 'event-text'));
      const play = button('播放', () => player.open(row, slot), 'inline-retry');
      if (row.size > host.MAX_AUDIO || !['audio/mp4','audio/wav'].includes(row.media_type)) {
        play.disabled = true; play.textContent = '暂不支持播放';
      }
      const info = button('处理状态与记录', () => recordingDetails(ctx, ui, gateway, row, details), 'inline-retry');
      const remove = button('删除原件', async () => {
        if (signal.aborted || remove.disabled || !win.confirm(`删除 ${stamp} 的服务器录音原件？此操作不可撤销。设备文件和已有记录将保留。`)) return;
        remove.disabled = true;
        try {
          await request(`${MATERIALS}/${row.id}`, signal, {method:'DELETE'});
          if (signal.aborted) return;
          player.close(row.id); details.replaceChildren(); pane.remove(); message.textContent = '已删除服务器原件。';
        } catch (error) {
          if (signal.aborted) return;
          remove.disabled = false;
          notice.textContent = error?.status === 409 ? '录音正在交接或处理，请稍后再删除。' : '无法确认删除结果，请刷新录音。';
        }
      }, 'inline-retry');
      controls.append(play, ' ', info, ' ', button('当天时间线', () => go(dateParams({date:core.dateOf(row.captured_at, ui.zone)})), 'inline-retry'), ' ', remove);
      pane.append(controls, notice, slot, details); return pane;
    }
    async function load() {
      if (busy || signal.aborted) return;
      busy = true; more.hidden = true; message.textContent = '正在读取设备录音…';
      const path = recordingQuery(day, ui.zone, source, before);
      const result = path ? await gateway.get(path) : {};
      if (signal.aborted) return;
      busy = false;
      if (!result.ok || !recordingPage(result.data, source, day, ui.zone, seen)) {
        message.textContent = result.error?.kind === 'notfound' ? '当前实例未开放设备录音，仍可浏览时间线。' : '无法读取录音列表，请重试。';
        more.hidden = false; more.textContent = '重试读取'; return;
      }
      for (const row of result.data.items) {
        seen.add(row.id); addDevice(row.source); list.append(card(row));
      }
      before = result.data.next_before;
      message.textContent = list.firstChild ? '' : '没有符合筛选条件的录音。';
      more.textContent = '加载更多录音'; more.hidden = !before;
    }
    return load();
  }

  function mount(ctx) {
    const {signal, viewport, el, navigateQuery, collapseSidebar} = ctx;
    const route = streamQuery(ctx.route.query), chatEnabled = ctx.session?.chat_evidence_read === true;
    const gateway = createGateway(ctx);
    const ui = createReader(ctx, 'feed web-reader-feed sequential-feed');
    if (host?.materialRequest && one(ctx.route.query, 'panel') === 'recordings') return mountRecordings(ctx, ui, gateway);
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
    if (host?.materialRequest) filters.append(ctx.button('设备录音', () => {
      collapseSidebar(); navigateQuery(new URLSearchParams({panel:'recordings'}), {focus:true});
    }));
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

  return {icon, allows, mount, streamQuery, streamParams, streamKinds, validEvent, transcriptPanel, mountRecordings, recordingPlayer, recordingQuery, processingText};
});
