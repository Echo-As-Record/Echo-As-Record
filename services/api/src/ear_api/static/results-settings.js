'use strict';
window.EarResultsSettings = function (win, navigate, navigateBundle) {
  const doc = win.document;
  const $ = id => doc.getElementById(id);
  const nav = $('results-settings-nav');
  const progress = $('results-settings-nav-status');
  const panels = new Map([...doc.querySelectorAll('#results-settings-content [data-setting-id]')]
    .map(panel => [panel.dataset.settingId, panel]));
  const links = new Map();
  let loaded = false, loading = false, active = false, selected = null, search = '', model = null, modules = null, current = null;
  function itemHref(id) {
    const q = new URLSearchParams(search);
    q.set('view', 'settings'); q.set('item', id);
    return '/results/?' + q.toString();
  }
  function paint() {
    if (!active) return;
    const id = links.has(selected) ? selected : links.keys().next().value;
    for (const [key, link] of links) {
      link.href = itemHref(key);
      if (key === id) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    for (const [key, panel] of panels) panel.hidden = key !== id;
    $('results-settings-empty').hidden = !loaded || id !== undefined;
    if (id === current) return;
    if (current === 'module-center') modules?.hide();
    if (current === 'model-gateway') model?.hide();
    current = id;
    if (id === 'model-gateway' && !model) model = win.EarModelSettings(panels.get(id));
    if (id === 'module-center') {
      if (modules) modules.show();
      else modules = win.EarModuleCenter(panels.get(id), navigateBundle);
    }
  }
  async function load() {
    if (loaded || loading) return;
    loading = true;
    progress.hidden = false; progress.textContent = '正在读取可用设置…';
    try {
      const res = await win.fetch('/v1/settings/navigation', {
        method: 'GET', mode: 'same-origin', redirect: 'error', credentials: 'omit',
        cache: 'no-store', signal: AbortSignal.timeout(10000)
      });
      if (!res.ok) throw Error();
      const {groups} = await res.json();
      if (!Array.isArray(groups) || groups.length > 8) throw Error();
      for (const group of groups) {
        if (!group || typeof group.label !== 'string' || !Array.isArray(group.items) || group.items.length > 32) continue;
        const section = doc.createElement('section');
        const heading = doc.createElement('h3'); heading.textContent = group.label;
        const list = doc.createElement('ul');
        for (const item of group.items) {
          if (!item || !panels.has(item.id) || links.has(item.id) || typeof item.label !== 'string') continue;
          const cell = doc.createElement('li');
          const a = doc.createElement('a'); a.className = 'day'; a.textContent = item.label;
          a.href = itemHref(item.id);
          a.addEventListener('click', event => {
            if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            event.preventDefault(); navigate(item.id);
          });
          links.set(item.id, a); cell.append(a); list.append(cell);
        }
        if (list.childElementCount) { section.append(heading, list); nav.append(section); }
      }
      loaded = true; progress.hidden = true; paint();
    } catch (_) { progress.textContent = '暂时无法读取设置。切换视图后可重试。'; }
    finally { loading = false; }
  }
  function visible(show) {
    for (const id of ['results-list-head','week-pages','results-list-footer','results-feed']) $(id).hidden = show;
    for (const id of ['results-settings-menu','results-settings-content']) $(id).hidden = !show;
    if (show) $('source-filters').hidden = true;
    $('reader').setAttribute('aria-labelledby', show ? 'results-settings-heading' : 'reading-date');
  }
  return {
    show(id, query) { active = true; selected = id; search = query; visible(true); paint(); void load(); },
    hide() { active = false; model?.hide(); modules?.hide(); current = null; visible(false); }
  };
};
