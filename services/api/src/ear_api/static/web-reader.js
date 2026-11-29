/* Shared, read-only UI utilities for installed reader views. No route dispatch or credentials. */
(function (root, factory) {
  'use strict';
  if (typeof module === 'object' && module.exports) module.exports = factory(require('./workspace.js'));
  else root.EarWebReader = factory(root.EarWorkspace);
})(typeof window !== 'undefined' ? window : globalThis, function (workspace) {
  'use strict';
  const {core, md, client} = workspace;
  const MIN_DATE = '1900-01-01';
  const MAX_DATE = '9999-12-26'; // Last Sunday of a full, four-digit-year week.
  const COVERAGE_SLOT_MS = 300000;
  const TRACKS = { timeline: '时间线事件分布', activity: '活动覆盖' };
  const invalid = { message: '返回的数据不完整或格式异常。' };
  function validDate(s) {
    if (typeof s !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(s) || s < MIN_DATE || s > MAX_DATE) return false;
    return core.shiftDay(s, 0) === s;
  }
  function weekStart(date) {
    if (!validDate(date)) return null;
    const dayOfWeek = new Date(date + 'T00:00:00Z').getUTCDay();
    return core.shiftDay(date, -((dayOfWeek + 6) % 7));
  }
  function datesFor(anchor) {
    const monday = weekStart(anchor);
    return monday ? Array.from({ length: 7 }, (_, i) => core.shiftDay(monday, i)) : [];
  }
  function validSpan(item) {
    const s = core.parseUtc(item.start), e = core.parseUtc(item.end);
    return s !== null && e !== null && e >= s;
  }
  function chronological(a, b) {
    // Preserve Storage's order when multiple records fall in the same millisecond.
    const micros = stamp => Number((stamp.slice(19, -1).slice(1) + '000000').slice(0, 6));
    return core.parseUtc(a.start) - core.parseUtc(b.start) || micros(a.start) - micros(b.start) || a.id.localeCompare(b.id);
  }
  function coverageSlots(range, bits) {
    const start = core.parseUtc(range.start), end = core.parseUtc(range.end);
    if (start === null || end === null || end <= start || typeof bits !== 'string' ||
        bits.length !== Math.ceil((end - start) / COVERAGE_SLOT_MS) || /[^01]/.test(bits)) return null;
    const spans = [];
    for (const run of bits.matchAll(/1+/g)) {
      spans.push([start + run.index * COVERAGE_SLOT_MS,
        Math.min(end, start + (run.index + run[0].length) * COVERAGE_SLOT_MS)]);
    }
    return spans;
  }
  function weekTracks(data, days) {
    if (!core.isObj(data) || data.slot_seconds !== COVERAGE_SLOT_MS / 1000) return null;
    const tracks = days.map(() => []);
    for (const [key, title] of Object.entries(TRACKS)) {
      const track = data[key];
      if (!core.isObj(track) || !['ready','partial','unavailable'].includes(track.state) ||
          !Array.isArray(track.days) || track.days.length !== days.length) return null;
      for (const [i, range] of days.entries()) {
        const bits = track.days[i];
        const spans = track.state === 'unavailable' ? (bits === '' ? [] : null) : coverageSlots(range, bits);
        if (!spans) return null;
        tracks[i].push({key, title, spans, state:track.state});
      }
    }
    return tracks;
  }
  function pageCursor(seen, next) {
    if (next !== null && seen.has(next)) return false;
    if (next !== null) seen.add(next);
    return true;
  }

  function one(query, key) {
    const values = query.getAll(key);
    return values.length === 1 ? values[0] : null;
  }
  function dateQuery(query) {
    const day = one(query, 'date');
    return validDate(day) ? {date:day, week:null} : {date:null, week:weekStart(one(query, 'week'))};
  }
  function dateParams({date, week}) {
    const p = new URLSearchParams();
    if (validDate(date)) p.set('date', date);
    else if (weekStart(week)) p.set('week', weekStart(week));
    return p;
  }
  function selectedDate(route, today) {
    return route.date || (route.week && route.week !== weekStart(today) ? route.week : today);
  }
  function allowsGet(method, path, pathname, keys, required = []) {
    if (method !== 'GET' || !client.pathOk(path, true)) return false;
    const [name, query] = path.split('?');
    if (name !== pathname) return false;
    const values = new URLSearchParams(query), seen = new Set();
    for (const key of values.keys()) {
      if (!keys.includes(key) || seen.has(key)) return false;
      seen.add(key);
    }
    return required.every(key => !!values.get(key));
  }
  const allowsCoverage = (method, path) => allowsGet(method, path, '/v1/week-coverage', ['days'], ['days']);

  // Adapt the scoped parsed-JSON request to Workspace's result shape, with the
  // old four-request limit. Every queued and in-flight read belongs to this mount.
  function createGateway({request, signal}) {
    let pending = [], inflight = 0;
    const stale = {stale:true};
    signal.addEventListener('abort', () => {
      for (const {resolve} of pending) resolve(stale);
      pending = [];
    }, {once:true});
    async function run({path, resolve}) {
      inflight++;
      try {
        const data = await request(path, signal);
        resolve(signal.aborted ? stale : core.isObj(data) ? {ok:true, data}
          : {ok:false, error:core.describeError({failure:'parse'})});
      } catch (error) {
        const details = Number.isInteger(error?.status) ? {status:error.status, code:error.code} : {
          failure:error?.name === 'TimeoutError' ? 'timeout' : error?.name === 'SyntaxError' ? 'parse' : 'network'
        };
        resolve(signal.aborted ? stale : {ok:false, error:core.describeError(details)});
      } finally {
        inflight--; pump();
      }
    }
    function pump() {
      while (!signal.aborted && inflight < 4 && pending.length) void run(pending.shift());
    }
    return {get(path) {
      if (signal.aborted) return Promise.resolve(stale);
      return new Promise(resolve => { pending.push({path, resolve}); pump(); });
    }};
  }

  function renderTools(win) {
    const doc = win.document;
    const mathNS = 'http://www.w3.org/1998/Math/MathML';
    const mathTags = new Set(('math semantics annotation mrow mi mo mn mtext mspace mfrac msqrt mroot ' +
      'msub msup msubsup munder mover munderover mtable mtr mtd mstyle mpadded mphantom menclose ' +
      'mmultiscripts mprescripts none').split(' '));
    const mathAttrs = new Set(('display encoding mathvariant mathcolor mathbackground mathsize stretchy ' +
      'symmetric fence separator accent accentunder largeop movablelimits form minsize maxsize lspace rspace ' +
      'linethickness bevelled scriptlevel displaystyle width height depth voffset rowspacing columnspacing ' +
      'rowlines columnlines rowalign columnalign columnspan rowspan notation').split(' '));
    function renderMath(tex, display) {
      try {
        const markup = win.katex.renderToString(tex, {
          displayMode:display, output:'mathml', strict:'ignore', throwOnError:true,
          maxExpand:200, maxSize:16, macros:Object.create(null),
          trust:() => { throw new Error('untrusted_math_command'); },
        });
        if (markup.length > 64000) return null;
        // Parse detached XML; never insert the generated HTML or arbitrary attributes.
        const tree = new win.DOMParser().parseFromString(markup, 'application/xml');
        const shell = tree.documentElement, math = shell.firstElementChild;
        if (shell.localName !== 'span' || shell.childElementCount !== 1 || math?.localName !== 'math') return null;
        let nodes = 0;
        function copy(node, depth = 0) {
          if (++nodes > 1500 || depth > 50) throw new Error('math_render_limit');
          if (node.nodeType === 3) return doc.createTextNode(node.nodeValue);
          if (node.namespaceURI !== mathNS || !mathTags.has(node.localName)) throw new Error('invalid_math_node');
          const result = doc.createElementNS(mathNS, node.localName);
          for (const a of node.attributes) {
            if (a.namespaceURI === null && mathAttrs.has(a.name) && a.value.length <= 200) result.setAttribute(a.name, a.value);
          }
          for (const child of node.childNodes) result.appendChild(copy(child, depth + 1));
          return result;
        }
        return copy(math);
      } catch (_) {
        // Invalid/unsupported or truncated TeX stays readable as its original text.
        return null;
      }
    }
    function markdown(text, truncated = '内容较长，此处只显示前一部分；可在高级工作台查看原始文本。') {
      const out = md.renderMarkdown(doc, text, win.katex ? renderMath : null);
      if (out.stats.truncated) {
        const msg = out.node.querySelector('.md-truncated');
        if (msg) msg.textContent = truncated;
      }
      return out.node;
    }
    return {markdown, inline:text => md.renderInline(doc, text).node};
  }

  function createReader(ctx, feedClass = 'feed') {
    const {win, el, viewport, reader, button, signal} = ctx;
    const doc = win.document, zone = core.makeZone('local');
    const today = () => core.dateOf(core.toIso(Date.now()), zone);
    const p = (text, cls = 'subtle') => el('p', cls, text);
    function status(text, cls) {
      const node = p(text, cls); node.setAttribute('role', 'status'); return node;
    }
    function retry(box, text, fn) {
      box.append(status(text, 'warning'), button('重试读取', fn, 'inline-retry'));
    }
    function errText(error) { return (error || invalid).message; }
    function dayName(date) {
      const [year, month, day] = date.split('-').map(Number);
      return new Intl.DateTimeFormat('zh-CN', { timeZone: 'UTC', year: 'numeric', month: 'long', day: 'numeric', weekday: 'short' })
        .format(new Date(Date.UTC(year, month - 1, day)));
    }
    function clockSpan(row) {
      const start = core.formatClock(row.start, zone, false), end = core.formatClock(row.end, zone, false);
      if (!start || !end) return '时间未记录';
      if (start.slice(0, 10) === end.slice(0, 10)) return `${start.slice(11)}–${end.slice(11)}`;
      return `${start.slice(5)} → ${end.slice(5)}`;
    }
    const feed = el('div', feedClass), heading = el('h2', 'reading-date');
    heading.id = 'results-module-heading';
    const coverage = el('div', 'day-coverage'), content = el('div');
    feed.append(heading, coverage, content);
    reader.replaceChildren(feed);
    const pane = viewport.closest('.reader-pane') || viewport;
    const visible = () => !signal.aborted && !pane.inert && viewport.clientHeight > 0;
    function on(target, event, fn, options = {}) {
      if (!signal.aborted) target.addEventListener(event, fn, target === signal ? options : {...options, signal});
    }
    function watchViewport(fn) {
      on(win, 'resize', fn);
      if (win.MutationObserver) {
        const observer = new win.MutationObserver(fn);
        observer.observe(pane, {attributes:true, attributeFilter:['inert']});
        on(signal, 'abort', () => observer.disconnect(), {once:true});
      }
    }
    function frame(fn) {
      let id = null;
      on(signal, 'abort', () => { if (id !== null) win.cancelAnimationFrame(id); }, {once:true});
      return () => {
        if (id !== null || signal.aborted) return;
        id = win.requestAnimationFrame(() => { id = null; if (!signal.aborted) fn(); });
      };
    }
    return {doc, zone, today, p, status, retry, errText, dayName, clockSpan, ...renderTools(win),
      heading, coverage, content, visible, on, watchViewport, frame};
  }

  // A week button hands the next mount an inert outgoing snapshot for motion only.
  // Nothing here caches records or coverage for reuse as data across mounts.
  const weekTransitions = new WeakMap();
  function mountCalendar(ctx, ui, gateway, {prefix, title, day, params, filters}) {
    const {win, sidebar, viewport, signal, el, link, button, hrefQuery, navigateQuery, collapseSidebar} = ctx;
    const {doc, zone, heading, coverage, dayName, p, on} = ui;
    const week = weekStart(day), weeks = el('div', 'week-pages'), items = el('div', 'days');
    items.id = `${prefix}-dates`;
    const reducedMotion = win.matchMedia('(prefers-reduced-motion: reduce)');
    const panel = sidebar.closest('[role="complementary"],aside') || sidebar;
    let slide = null, busy = false;
    const head = el('div', 'list-head'), label = el('h2', '', title);
    label.id = 'results-module-list-heading';
    const controls = el('nav', 'week-controls');
    controls.setAttribute('aria-label', '切换周');
    const previous = button('‹ 上一周', () => moveWeek(-1));
    const next = button('下一周 ›', () => moveWeek(1));
    previous.id = `${prefix}-previous`; next.id = `${prefix}-next`;
    previous.disabled = !weekStart(core.shiftDay(week, -7));
    next.disabled = !weekStart(core.shiftDay(week, 7));
    controls.append(previous, next); head.append(label, controls); weeks.append(items);
    sidebar.replaceChildren(head, ...(filters ? [filters] : []), weeks);
    heading.textContent = dayName(day);
    const groups = datesFor(day).map(date => {
      const query = params({date});
      const card = link(dayName(date), hrefQuery(query), 'day', () => {
        collapseSidebar();
        navigateQuery(query, {focus:true});
      });
      const mini = el('span', 'coverage-mini'), label = `${prefix}-coverage-${date}`;
      mini.id = label; mini.setAttribute('role', 'img'); card.append(mini);
      card.setAttribute('aria-describedby', label);
      if (date === day) card.setAttribute('aria-current', 'date');
      card.dataset.date = date; items.append(card);
      const group = {day:date, mini, range:core.dayBounds(date, zone), tracks:null};
      paintMini(group);
      return group;
    });
    const transition = weekTransitions.get(sidebar);
    if (transition) {
      win.clearTimeout(transition.timer); weekTransitions.delete(sidebar);
      if (transition.prefix === prefix && transition.week === week && !panel.inert) {
        if (transition.restoreFocus) (transition.step < 0 ? previous : next).focus({preventScroll:true});
        if (transition.outgoing && !reducedMotion.matches) animateWeek(transition.outgoing, transition.step);
      }
    }
    on(signal, 'abort', stopWeekSlide, {once:true});
    on(reducedMotion, 'change', () => { if (reducedMotion.matches) stopWeekSlide(); });
    ui.watchViewport(() => { if (panel.inert) stopWeekSlide(); });
    function moveWeek(step) {
      if (signal.aborted) return;
      const target = weekStart(core.shiftDay(week, step * 7));
      if (!target) return;
      const restoreFocus = controls.contains(doc.activeElement) || items.contains(doc.activeElement);
      let outgoing;
      if (!panel.inert && !reducedMotion.matches && typeof items.animate === 'function') {
        outgoing = items.cloneNode(true); outgoing.removeAttribute('id');
        outgoing.classList.add('week-outgoing'); outgoing.inert = true;
        outgoing.setAttribute('aria-hidden', 'true');
        for (const node of outgoing.querySelectorAll('[id],[aria-describedby]')) {
          node.removeAttribute('id'); node.removeAttribute('aria-describedby');
        }
      }
      const previousTransition = weekTransitions.get(sidebar);
      if (previousTransition) win.clearTimeout(previousTransition.timer);
      const state = {outgoing, week:target, step, prefix, restoreFocus};
      state.timer = win.setTimeout(() => { if (weekTransitions.get(sidebar) === state) weekTransitions.delete(sidebar); }, 1000);
      weekTransitions.set(sidebar, state);
      panel.scrollTop = 0;
      navigateQuery(params({week:target}), {focus:false, keepSidebar:true});
    }
    function stopWeekSlide() {
      if (!slide) return;
      const {outgoing, enter, exit} = slide;
      slide = null; enter.cancel(); exit.cancel(); outgoing.remove();
    }
    function animateWeek(outgoing, step) {
      const time = {duration:230, easing:'cubic-bezier(.24,.65,.3,1)'};
      const animate = (node, from, to) => node.animate(
        [{transform:`translateX(${from}%)`}, {transform:`translateX(${to}%)`}], time);
      weeks.append(outgoing);
      const enter = animate(items, step * 100, 0), exit = animate(outgoing, 0, -step * 100);
      slide = {outgoing, enter, exit}; enter.onfinish = enter.oncancel = stopWeekSlide;
    }
    function svg(tag, attrs) {
      const node = doc.createElementNS('http://www.w3.org/2000/svg', tag);
      for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
      return node;
    }
    function paintMini(g, state = g.range ? 'pending' : 'unavailable') {
      const metrics = g.tracks ?? Object.entries(TRACKS).map(([key, title]) => ({key,title,spans:[],state}));
      const start = g.range && core.parseUtc(g.range.start), end = g.range && core.parseUtc(g.range.end);
      const percent = ms => 100 * (ms - start) / (end - start);
      const desc = {pending:'读取中', error:'读取失败', partial:'部分来源不可读取', unavailable:'不可用'};
      g.mini.setAttribute('aria-label', metrics.map(m => `${m.title}：${desc[m.state] || (m.spans.length ? '有记录' : '无记录')}`).join('；'));
      g.mini.replaceChildren(...metrics.map(m => {
        const bar = svg('svg', {class:`coverage-bar coverage-${m.key}`, 'aria-hidden':'true', 'data-state':m.state, width:'100%', height:4});
        bar.append(svg('rect', {x:0,y:0,width:'100%',height:'100%',class:'coverage-track'}));
        for (const [first, last] of m.spans) {
          bar.append(svg('rect', {x:`${percent(first)}%`, y:0, width:`${percent(last)-percent(first)}%`, height:4, class:'coverage-span'}));
        }
        return bar;
      }));
    }
    function coverageStatus(failed) {
      const focused = coverage.contains(doc.activeElement);
      coverage.replaceChildren();
      if (failed) coverage.append(p('日期缩略读取失败', 'axis-status'), button('重试日期缩略', loadCoverage, 'axis-retry'));
      if (focused) (coverage.querySelector('button') || viewport).focus({preventScroll:true});
    }
    async function loadCoverage() {
      const valid = groups.filter(g => g.range);
      if (signal.aborted || busy || !valid.length) return;
      busy = true;
      for (const g of valid) paintMini(g);
      coverageStatus(false);
      const query = new URLSearchParams({days:valid.map(g => `${g.range.start}/${g.range.end}`).join(',')});
      const result = await gateway.get('/v1/week-coverage?' + query);
      if (signal.aborted) return;
      busy = false;
      const tracks = result.ok ? weekTracks(result.data, valid.map(g => g.range)) : null;
      valid.forEach((g, i) => { g.tracks = tracks?.[i]; paintMini(g, 'error'); });
      coverageStatus(!tracks);
    }
    void loadCoverage();
  }

  return {validDate, weekStart, datesFor, one, dateQuery, dateParams, selectedDate, validSpan, invalid,
    chronological, pageCursor, coverageSlots, weekTracks, allowsGet, allowsCoverage, createGateway, createReader, mountCalendar};
});
