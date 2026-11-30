/* Installed, read-only activity and notes view. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) {
    module.exports = factory(require('../../../core/api/src/ear_api/static/workspace.js'), require('../../../core/api/src/ear_api/static/web-reader.js'));
  } else {
    const {icon, allows, mount} = factory(root.EarWorkspace, root.EarWebReader);
    root.EarWebModules.register('activity-notes', {icon, allows, mount});
  }
})(typeof window !== 'undefined' ? window : globalThis, function (workspace, shared) {
  'use strict';
  const {core, pages} = workspace;
  const {one, dateQuery, dateParams, selectedDate, validDate, validSpan, chronological, pageCursor, invalid,
    allowsGet, allowsCoverage, createGateway, createReader, mountCalendar} = shared;
  const PAGE_SIZE = 30;
  const MAX_ACTIVITY_ROWS = 1000;
  const MAX_ARTIFACT_ROWS = 1000;
  const icon = `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.7">
    <rect x="4" y="5" width="16" height="16" rx="3"/><path d="M8 3v4m8-4v4M4 10h16M8 14h8m-8 3h5"/>
  </svg>`;

  const parseVersion = v => /^(?:[1-9]\d{0,9})$/.test(v || '') && Number(v) <= 2147483647 ? Number(v) : null;
  function activityQuery(query) {
    const id = one(query, 'activity'), v = one(query, 'version');
    const validId = core.isId(id);
    const version = parseVersion(v);
    return {...dateQuery(query), id:validId ? id : null, version:validId ? version : null};
  }
  function activityParams(target) {
    const query = dateParams(target);
    if (core.isId(target.id)) {
      query.set('activity', target.id);
      const version = parseVersion(String(target.version));
      if (version) query.set('version', String(version));
    }
    return query;
  }
  function allows(method, path) {
    if (allowsCoverage(method, path)) return true;
    const name = typeof path === 'string' && path.split('?')[0];
    if (name === '/v1/timeline' || name === '/v1/records/artifact') {
      return allowsGet(method, path, name, ['limit', 'cursor', 'start', 'end'], ['limit', 'start', 'end']);
    }
    const prefix = '/v1/records/activity/';
    if (!name || !name.startsWith(prefix) || !core.isId(name.slice(prefix.length))) return false;
    return allowsGet(method, path, name, ['version']) && (!path.includes('?') ||
        parseVersion(new URLSearchParams(path.split('?')[1]).get('version')) !== null);
  }
  // Assume no link between two activities solely because their intervals overlap.
  function notesFor(items, id) {
    return items.filter((row) => row.current && row.payload.activity_id === id);
  }

  async function mount(ctx) {
    const {win, signal, el, link, button, viewport, hrefQuery, navigateQuery} = ctx;
    const route = activityQuery(ctx.route.query), gateway = createGateway(ctx);
    const api = pages.createData({get:path => gateway.get(path.replace(/^\/v1\/records\/activity(?=\?)/, '/v1/timeline'))});
    const ui = createReader(ctx, 'feed web-reader-feed');
    const {doc, zone, p, status, retry, errText, clockSpan, markdown, inline} = ui;
    const href = target => hrefQuery(activityParams(target));
    const navigate = target => navigateQuery(activityParams(target), {focus:true, keepSidebar:true});
    // An id-only deep link derives its civil date from the authorized record.
    let day = selectedDate(route, ui.today()), prefetched;
    if (route.id && !route.date && !route.week) {
      ui.heading.textContent = '活动与笔记';
      ui.content.append(status('正在读取指定活动…', 'daily-state'));
      prefetched = await api.record('activity', route.id, route.version);
      if (signal.aborted) return;
      const actual = prefetched.ok && core.dateOf(prefetched.rec.start, zone);
      if (validDate(actual)) day = actual;
    }
    mountCalendar(ctx, ui, gateway, {prefix:'activity-notes', title:'活动与笔记', day, params:activityParams});
    const range = core.dayBounds(day, zone);
    const group = {day, range, rows:new Map(), seen:new Set(), examined:0, cursor:null,
      busy:false, error:null, activityLoaded:false, incomplete:false};
    const timeline = el('div', 'timeline-list'), extra = el('div', 'linked-activity'), message = el('div', 'daily-state');
    const v = {group, timeline, extra, message, cards:new Map(), lazy:new WeakMap(), active:null};
    v.observer = win.IntersectionObserver ? new win.IntersectionObserver(entries => {
      if (!ui.visible()) return;
      for (const {target, isIntersecting} of entries) {
        const d = v.lazy.get(target);
        if (isIntersecting && d && !d.noteStarted) { v.observer.unobserve(target); void notePage(d); }
      }
    }, {root:viewport, rootMargin:'12% 0px'}) : null;
    ui.on(signal, 'abort', () => v.observer?.disconnect(), {once:true});
    ui.content.replaceChildren(extra, timeline, message);
    viewport.scrollTop = 0;
    const queueActive = ui.frame(() => {
      if (!ui.visible()) return;
      const edge = viewport.getBoundingClientRect().top + Math.min(90, viewport.clientHeight * .25);
      let id = null;
      if (extra.offsetHeight && extra.getBoundingClientRect().bottom > edge) { markActive(v, null); return; }
      for (const card of timeline.children) {
        if (card.getBoundingClientRect().top > edge && id) break;
        id = card.dataset.activity;
      }
      markActive(v, id);
    });
    ui.on(viewport, 'scroll', queueActive, {passive:true});
    ui.watchViewport(() => {
      if (ui.visible()) { resumeNotes(v); queueActive(); }
    });
    group.activities = loadDay(group);
    void showLinkedActivity(prefetched);

    function section(parent, title) {
      const node = el('section', 'reading-section'); node.append(el('h4', '', title)); parent.append(node); return node;
    }
    function markActive(v, id) {
      if (v.active === id) return;
      v.cards.get(v.active)?.querySelector('.axis-marker')?.removeAttribute('aria-current');
      v.active = id;
      v.cards.get(id)?.querySelector('.axis-marker')?.setAttribute('aria-current', 'true');
    }
    async function loadDay(g) {
      if (signal.aborted || g.busy) return;
      const range = g.range;
      if (!range) { g.error = { message: '此日期在当前时区无法换算。' }; paintFeed(v); return; }
      g.busy = true; g.error = null; paintFeed(v);
      const r = await api.list('activity', { range, limit: PAGE_SIZE, cursor: g.cursor });
      if (signal.aborted) return;
      g.busy = false; g.activityLoaded = true;
      if (!r.ok) g.error = r.error || invalid;
      else if (!pageCursor(g.seen, r.page.nextCursor)) g.error = invalid;
      else {
        g.examined += r.page.items.length + r.page.dropped;
        for (const row of r.page.items) {
          if (!validSpan(row)) { g.incomplete = true; continue; }
          if (row.current) g.rows.set(row.id, row);
        }
        g.cursor = r.page.nextCursor;
        if (g.cursor && (g.examined >= MAX_ACTIVITY_ROWS || g.seen.size >= Math.ceil(MAX_ACTIVITY_ROWS / PAGE_SIZE))) {
          g.incomplete = true; g.cursor = null;
        }
        g.incomplete ||= !!r.page.dropped;
      }
      paintFeed(v);
    }
    async function notePage(d) {
      if (signal.aborted || !d.noteBox || d.noteBusy) return;
      d.noteStarted = true;
      d.noteBusy = true; paintNotes(d);
      const { start, end } = d.activity;
      const range = { start, end: core.parseUtc(start) === core.parseUtc(end) ? core.toIso(core.parseUtc(end) + 1000) : end };
      const r = await api.list('artifact', { range, limit: PAGE_SIZE, cursor: d.noteCursor });
      if (signal.aborted) return;
      d.noteBusy = false;
      if (!r.ok || !pageCursor(d.noteSeen, r.page.nextCursor)) d.noteError = r.error || invalid;
      else {
        d.noteError = null;
        d.noteExamined += r.page.items.length + r.page.dropped;
        for (const note of notesFor(r.page.items, d.activity.id)) d.notes.set(note.id, note);
        d.noteCursor = r.page.nextCursor;
        if (d.noteCursor && (d.noteExamined >= MAX_ARTIFACT_ROWS || d.noteSeen.size >= Math.ceil(MAX_ARTIFACT_ROWS / PAGE_SIZE))) {
          d.noteIncomplete = true; d.noteCursor = null;
        }
        d.noteIncomplete ||= !!r.page.dropped;
      }
      paintNotes(d);
    }
    function paintNotes(d) {
      const box = d.noteBox, focus = box.contains(doc.activeElement);
      box.replaceChildren();
      [...d.notes.values()].sort(chronological).forEach((item, index) => {
        const node = el('article', 'note');
        if (d.notes.size > 1) node.append(p(`笔记 ${index + 1}`, 'note-count'));
        if (typeof item.payload.body_md === 'string' && item.payload.body_md.trim()) node.append(markdown(item.payload.body_md));
        else node.append(p('此笔记没有可读正文。'));
        box.append(node);
      });
      if (d.noteBusy) box.append(status('正在读取关联笔记…'));
      else if (d.noteError) retry(box, `读取笔记失败：${errText(d.noteError)}`, () => notePage(d));
      else if (d.noteCursor) box.append(status('关联结果尚未加载完整。'), button('继续查找关联笔记', () => notePage(d)));
      else if (d.noteIncomplete) box.append(status('未能完整核对关联笔记；不能据此判断没有笔记。', 'warning'));
      else if (!d.notes.size) box.append(status('暂未查到这项活动的关联笔记。'));
      if (focus) (box.querySelector('button') || box.closest('.feed-activity')).focus({preventScroll:true});
      queueActive();
    }
    function activityCard(v, row, historical = null, target = null) {
      const pane = el('article', 'feed-activity');
      pane.tabIndex = -1;
      pane.dataset.activity = row.id;
      pane.dataset.version = String(row.version);
      const heading = el('h3');
      if (core.plainText(row.payload.title_md, 200)) heading.append(inline(row.payload.title_md));
      else heading.textContent = '未命名活动';
      const head = el('header', 'reading-head');
      const stamp = core.formatClock(row.start, zone, false);
      if (stamp) {
        const time = el('time', '', stamp.slice(11));
        time.dateTime = row.start;
        // The marker and the title occupy the same header row, regardless of note height.
        const to = { date: v.group.day, id: row.id };
        const marker = !historical && v.group.rows.has(row.id)
          ? link('', href(to), 'axis-marker', () => {
            if (route.id === row.id && !route.version && v.cards.get(row.id) === pane) jump(pane, true);
            else navigate(to);
          }) : el('span', 'axis-marker');
        marker.dataset.activity = row.id;
        if (marker.tagName === 'A') marker.setAttribute('aria-label', `${clockSpan(row)} ${heading.textContent}`);
        marker.append(time);
        head.append(marker);
      }
      head.append(heading, p(clockSpan(row), 'time'));
      if (historical) {
        const hint = p(historical, 'warning');
        if (target) hint.append(' ', link('查看当前版本', href(target), '', () => navigate(target)));
        head.append(hint);
      }
      pane.append(head);
      if (typeof row.payload.description_md === 'string' && row.payload.description_md.trim()) {
        section(pane, '活动概述').append(markdown(row.payload.description_md));
      }
      const notes = section(pane, '笔记');
      if (historical) notes.append(p('历史版本不显示现行笔记。'), link('在高级工作台追溯', '/workspace/' + core.recordHash('activity', row.id, row.version)));
      else if (!validSpan(row)) notes.append(p('活动缺少有效时间，暂不能查询关联笔记。', 'warning'));
      else {
        const noteBox = el('div'); noteBox.append(p('滚动至此时读取笔记…'));
        notes.append(noteBox);
        const state = { activity:row, noteBox, notes:new Map(), noteSeen:new Set(), noteCursor:null, noteExamined:0};
        v.lazy.set(pane, state);
        if (v.observer) v.observer.observe(pane);
        else noteBox.replaceChildren(button('读取笔记', () => notePage(state)));
      }
      return pane;
    }
    function paintFeed(v) {
      const {group:g, timeline, message, cards} = v;
      let before = null;
      for (const row of [...g.rows.values()].sort(chronological).reverse()) {
        if (!cards.has(row.id)) cards.set(row.id, activityCard(v, row));
        const card = cards.get(row.id);
        if (card.parentNode !== timeline || card.nextSibling !== before) timeline.insertBefore(card, before);
        before = card;
      }
      const restore = message.contains(doc.activeElement);
      message.replaceChildren();
      if (g.busy || !g.activityLoaded && !g.error) message.append(status('正在读取当天活动…'));
      else if (g.error) retry(message, `读取活动失败：${errText(g.error)}`, () => loadDay(g));
      else if (g.cursor) message.append(button('加载更多活动', () => loadDay(g)));
      else if (g.incomplete) message.append(status('部分结果未能显示。', 'warning'));
      else if (!cards.size && !v.extra.firstChild) message.append(status('该日暂无可见活动。'));
      if (restore) (message.querySelector('button') || viewport).focus({preventScroll:true});
      queueActive();
    }
    function jump(node, focus) {
      if (focus) node.focus({preventScroll:true});
      viewport.scrollTop += node.getBoundingClientRect().top - viewport.getBoundingClientRect().top;
      queueActive();
    }
    function resumeNotes(v) {
      if (!v.observer) return;
      for (const card of [...v.timeline.children, ...v.extra.children]) {
        const note = v.lazy.get(card);
        if (note && !note.noteStarted) {
          v.observer.unobserve(card);
          v.observer.observe(card);
        }
      }
    }
    async function showLinkedActivity(prefetched) {
      const {id, version} = route;
      if (!id || signal.aborted) return;
      if (!version) {
        if (!v.cards.has(id)) await group.activities;
        if (signal.aborted) return;
        const card = v.cards.get(id);
        if (card) { jump(card, true); return; }
      }
      extra.replaceChildren(status('正在读取指定活动…', 'daily-state'));
      const [r, current] = await Promise.all([prefetched || api.record('activity', id, version), version ? api.record('activity', id) : null]);
      if (signal.aborted) return;
      extra.replaceChildren();
      if (!r.ok) {
        if (r.error?.kind === 'notfound') extra.append(status('该活动或版本不存在，或当前不可读取。', 'warning'));
        else retry(extra, `读取活动失败：${errText(r.error)}`, () => showLinkedActivity());
        return;
      }
      // A historical snapshot can still say active; compare to the separately read current version.
      const historical = !r.rec.current ? '这项活动已被整体替代。' : version && !current?.ok ? '这是指定版本；无法确认是否仍为当前版本。' :
        version && (current.rec.version !== r.rec.version || !current.rec.current) ? '你正在阅读历史版本。' : null;
      const existing = v.cards.get(id);
      if (!historical && existing && existing.dataset.version === String(r.rec.version)) { jump(existing, true); return; }
      const target = historical && current?.ok && current.rec.current
        ? {date:core.dateOf(current.rec.start, zone) || day, id} : null;
      const card = activityCard(v, r.rec, historical, target);
      extra.append(card); paintFeed(v); jump(card, true);
    }
  }

  return {icon, allows, mount, activityQuery, activityParams, notesFor};
});
