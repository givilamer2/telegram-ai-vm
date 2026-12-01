/* Add a consistent NEXT control to the top-right toolbar of every theme.
   The shell listens for `agent-series-next` and advances the enabled order. */
(() => {
  'use strict';
  const HOSTS = ['live', 'sys', 'neural', 'hq'];
  const ARROW = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14"/><path d="m13 6 6 6-6 6"/></svg>';

  const go = () => window.dispatchEvent(new CustomEvent('agent-series-next'));

  function iconButton() {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'icon-btn series-next';
    b.title = 'Next page';
    b.setAttribute('aria-label', 'Next page');
    b.innerHTML = ARROW;
    b.addEventListener('click', go);
    return b;
  }

  function textButton(cls) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = cls + ' series-next';
    b.textContent = 'NEXT';
    b.title = 'Next page';
    b.setAttribute('aria-label', 'Next page');
    b.addEventListener('click', go);
    return b;
  }

  function add(root, selector, factory) {
    root.querySelectorAll(selector).forEach(container => {
      if (container.querySelector('[data-series-next]')) return;
      const b = factory();
      b.setAttribute('data-series-next', '1');
      container.appendChild(b);
    });
  }

  function scan() {
    for (const id of HOSTS) {
      const host = document.getElementById('host-' + id);
      const root = host && host.shadowRoot;
      if (!root) continue;
      add(root, '.hud-right', iconButton);
      add(root, '.tools, .m-btns', () => textButton('tb'));
      add(root, '.hql-actions', () => textButton('hql-btn'));
    }
  }

  scan();
  setInterval(scan, 400);
  window.addEventListener('agent-series-theme', () => setTimeout(scan, 60));
})();
