'use strict';
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory;
  else root.EarResultsSettings = factory;
})(typeof window !== 'undefined' ? window : globalThis, function (win, navigate, navigateBundle, localControllers = {}) {
  const doc = win.document;
  const $ = id => doc.getElementById(id);
  const nav = $('results-settings-nav');
  const progress = $('results-settings-nav-status');
  const panels = new Map([...doc.querySelectorAll('#results-settings-content [data-setting-id]')]
    .map(panel => [panel.dataset.settingId, panel]));
  const categories = new Map([
    ['collection-modules', 'collection'], ['preprocessing-modules', 'preprocessing'],
    ['application-modules', 'application']
  ]);
  const mounts = new Map();
  if (typeof win.EarModelSettings === 'function') {
    mounts.set('model-gateway', panel => win.EarModelSettings(panel));
  }
  if (typeof win.EarModuleCenter === 'function') {
    for (const [id, category] of categories) {
      mounts.set(id, panel => win.EarModuleCenter(panel, category, navigateBundle));
    }
  }
  const links = new Map(), controllers = new Map();
  const personalNav = $('personal-settings-nav'), moduleNav = $('user-modules-setting-nav');
  const localLinks = new Map([
    ['account', $('account-settings-link')], ['user-modules', $('user-modules-link')]
  ].filter(([, anchor]) => anchor));
  const localVisible = new Set();
  personalNav?.remove();
  for (const [id, anchor] of localLinks) {
    anchor.addEventListener('click', event => {
      if (!localVisible.has(id) || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault(); navigate(id);
    });
  }
  let mountModule;
  let loaded = false, loading = false, active = false, selected = null, search = '', current = null, coreDefault;

  function deactivate() {
    (localControllers[current] ?? controllers.get(current))?.hide?.();
    current = null;
  }
  function itemHref(id) {
    const q = new URLSearchParams(search);
    q.set('view', 'settings'); q.set('item', id);
    return '/results/?' + q.toString();
  }
  function addCollectionPanel(item) {
    const panel = doc.createElement('article');
    panel.id = 'results-collection-modules'; panel.className = 'embedded-module-center';
    panel.hidden = true; panel.dataset.settingId = item.id;
    const heading = doc.createElement('h2'); heading.textContent = item.label;
    heading.id = 'results-collection-modules-heading';
    panel.setAttribute('aria-labelledby', heading.id);
    const help = doc.createElement('p'); help.className = 'subtle';
    help.textContent = '启用或停用已接入管理的采集渠道，不会自动导入历史记录。';
    panel.append(heading, help);
    $('results-settings-content').append(panel);
    panels.set(item.id, panel);
    return true;
  }
  function addModulePanel(groupId, item) {
    if (groupId === 'core' && item.id === 'collection-modules' && mounts.has(item.id)) {
      return addCollectionPanel(item);
    }
    if (groupId !== 'preprocessing-settings' && groupId !== 'application-settings') return false;
    const modules = win.EarResultsModules;
    const view = modules?.settingsView?.(item);
    if (!view || typeof modules.settingsHost !== 'function') return false;
    const panel = doc.createElement('article');
    panel.className = 'settings-panel'; panel.hidden = true; panel.dataset.settingId = view.key;
    const heading = doc.createElement('h2'); heading.textContent = view.label;
    heading.id = `results-${view.key}-heading`;
    panel.setAttribute('aria-labelledby', heading.id);
    const slot = doc.createElement('div'); panel.append(heading, slot);
    $('results-settings-content').append(panel);
    panels.set(view.key, panel);
    mounts.set(view.key, () => (mountModule ??= win.EarResultsModules.settingsHost(win))(view, slot));
    return true;
  }
  function paint() {
    if (!active) return;
    const id = localVisible.has(selected) || links.has(selected) ? selected
      : localVisible.values().next().value ?? coreDefault ?? links.keys().next().value;
    for (const [key, anchor] of localLinks) {
      if (id === key && localVisible.has(key)) anchor.setAttribute('aria-current', 'page');
      else anchor.removeAttribute('aria-current');
    }
    for (const [key, link] of links) {
      link.href = itemHref(key);
      if (key === id) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    for (const [key, panel] of panels) panel.hidden = key !== id;
    $('results-settings-empty').hidden = !loaded || id !== undefined;
    if (id === current) return;
    deactivate();
    current = id;
    if (id === undefined) return;
    if (localVisible.has(id)) localControllers[id].show();
    else if (controllers.has(id)) controllers.get(id).show?.();
    else controllers.set(id, mounts.get(id)(panels.get(id)));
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
        if (group.id === 'core') section.dataset.settingsGroup = 'core';
        const heading = doc.createElement('h3'); heading.textContent = group.label;
        const list = doc.createElement('ul');
        for (const item of group.items) {
          if (!item || links.has(item.id) || localLinks.has(item.id) || typeof item.label !== 'string' || !item.label.trim()) continue;
          if (panels.has(item.id) ? !mounts.has(item.id) : !addModulePanel(group.id, item)) continue;
          if (group.id === 'core') coreDefault ??= item.id;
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
    show(id, query, {account = false, modules = false} = {}) {
      localVisible.clear();
      if (account && localControllers.account && localLinks.has('account') && panels.has('account')) {
        localVisible.add('account');
        if (modules && localControllers['user-modules'] && localLinks.has('user-modules') && panels.has('user-modules')) {
          localVisible.add('user-modules');
        }
      }
      if (personalNav && localVisible.has('account')) {
        personalNav.hidden = false;
        if (personalNav.parentNode !== nav) nav.prepend(personalNav);
      } else personalNav?.remove();
      if (moduleNav) moduleNav.hidden = !localVisible.has('user-modules');
      active = true; selected = id === 'module-center' ? 'preprocessing-modules' : id; search = query;
      visible(true); paint(); void load();
    },
    hide() {
      active = false; deactivate(); visible(false); localVisible.clear();
      personalNav?.remove();
      if (moduleNav) moduleNav.hidden = true;
      for (const [id, anchor] of localLinks) {
        anchor.removeAttribute('aria-current');
        const panel = panels.get(id);
        if (panel) panel.hidden = true;
      }
    }
  };
});
