'use strict';
(function () {
  const nav = document.getElementById('settings-nav');
  if (!nav) return;
  const state = document.getElementById('settings-nav-status');
  const empty = document.getElementById('settings-empty');
  const back = document.getElementById('settings-back');
  const panels = new Map([...document.querySelectorAll('[data-setting-id]')].map(el => [el.dataset.settingId, el]));
  const params = new URLSearchParams(window.location.search);
  const previous = params.get('return');
  const query = new URLSearchParams();
  if (previous && previous.length <= 512) {
    const source = new URLSearchParams(previous);
    for (const key of ['date', 'week', 'activity', 'version', 'view', 'source']) {
      const value = source.get(key);
      if (value && value.length <= 80) query.set(key, value);
    }
  }
  back.href = '/results/' + (query.size ? '?' + query.toString() : '');
  const navLinks = new Map();

  function select() {
    const requested = new URLSearchParams(window.location.search).get('item');
    const current = navLinks.has(requested) ? requested : navLinks.keys().next().value;
    for (const [id, link] of navLinks) {
      if (id === current) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    for (const [id, panel] of panels) panel.hidden = id !== current;
    empty.hidden = current !== undefined;
  }

  async function start() {
    try {
      const res = await fetch('/v1/settings/navigation', {
        method: 'GET', mode: 'same-origin', credentials: 'omit', redirect: 'error',
        cache: 'no-store', signal: AbortSignal.timeout(10000)
      });
      if (!res.ok) throw Error();
      const {groups} = await res.json();
      if (!Array.isArray(groups) || groups.length > 8) throw Error();
      for (const group of groups) {
        if (!group || typeof group.label !== 'string' || !Array.isArray(group.items) || group.items.length > 32) continue;
        const section = document.createElement('section');
        const heading = document.createElement('h2');
        heading.textContent = group.label;
        section.append(heading);
        const list = document.createElement('ul');
        for (const item of group.items) {
          if (!item || !panels.has(item.id) || navLinks.has(item.id) || typeof item.label !== 'string') continue;
          const cell = document.createElement('li');
          const link = document.createElement('a');
          link.textContent = item.label;
          const options = new URLSearchParams({item: item.id});
          if (query.size) options.set('return', query.toString());
          link.href = '/settings/?' + options.toString();
          link.addEventListener('click', event => {
            if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            history.pushState(null, '', link.href);
            select();
          });
          navLinks.set(item.id, link);
          cell.append(link);
          list.append(cell);
        }
        if (list.childElementCount) {
          section.append(list);
          nav.append(section);
        }
      }
      select();
      state.hidden = true;
    } catch (_) {
      state.textContent = '暂时无法读取设置导航。';
      // The established model panel keeps its own authorization and errors.
    }
  }
  window.addEventListener('popstate', () => { if (state.hidden) select(); });
  void start();
})();
