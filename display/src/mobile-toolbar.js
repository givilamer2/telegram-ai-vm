(() => {
  'use strict';

  // The two 2D desktop boards do not have a usable portrait layout. On a
  // narrow screen, open them in a readable desktop-width / zoomed view with
  // native panning. The other themes already adapt.
  const mode = { ops: true, spider: true };
  const media = window.matchMedia('(max-width: 1100px)');
  let current = document.documentElement.dataset.series || 'live';

  const bar = document.createElement('div');
  bar.id = 'mobile-theme-bar';
  bar.hidden = true;
  const themesButton = document.createElement('button');
  themesButton.type = 'button';
  themesButton.textContent = 'THEMES';
  themesButton.setAttribute('aria-label', 'Open theme picker');
  const viewButton = document.createElement('button');
  viewButton.type = 'button';
  viewButton.textContent = 'FIT';
  viewButton.setAttribute('aria-label', 'Toggle readable desktop view');
  bar.append(themesButton, viewButton);
  document.body.append(bar);

  function hostFor(id) {
    return document.getElementById('host-' + id);
  }

  function apply(id, enabled) {
    const shadow = hostFor(id)?.shadowRoot;
    if (!shadow) return;
    const existing = shadow.querySelector('style[data-mobile-desktop]');
    if (!enabled || !media.matches) {
      if (existing) {
        existing.remove();
        window.dispatchEvent(new Event('resize'));
      }
      return;
    }
    if (existing) return;
    const style = document.createElement('style');
    style.setAttribute('data-mobile-desktop', '1');
    if (id === 'ops') {
      style.textContent = [
        ':host{overflow:auto!important}',
        '.app{width:1280px!important;max-width:none!important}',
        '.stage{height:560px!important;max-height:560px!important}',
        '.panels{grid-template-columns:repeat(4,minmax(0,1fr))!important}'
      ].join('');
    } else if (id === 'spider') {
      style.textContent = [
        '.fit{overflow:auto!important}',
        '.hint{display:none!important}',
        '.board{left:0!important;top:0!important;transform:scale(calc(var(--s) * 4))!important;transform-origin:top left!important}'
      ].join('');
    }
    if (!style.textContent) return;
    shadow.append(style);
    // OPS recomputes its canvas from the stage's new width.
    window.dispatchEvent(new Event('resize'));
  }

  function clearAll() {
    for (const id of ['ops', 'spider']) {
      hostFor(id)?.shadowRoot?.querySelector('style[data-mobile-desktop]')?.remove();
    }
  }

  function update(id) {
    current = id || document.documentElement.dataset.series || current || 'live';
    const visible = media.matches && (current === 'ops' || current === 'spider');
    bar.hidden = !visible;
    if (!visible) {
      clearAll();
      return;
    }
    const desktop = mode[current] !== false;
    viewButton.textContent = desktop ? 'FIT' : 'DESKTOP';
    viewButton.title = desktop ? 'Show the full layout' : 'Use a readable desktop-width view';
    apply(current, desktop);
  }

  themesButton.addEventListener('click', () => {
    const shadow = hostFor(current)?.shadowRoot;
    shadow?.querySelector('[data-series-pick]')?.click();
  });

  viewButton.addEventListener('click', () => {
    if (current !== 'ops' && current !== 'spider') return;
    mode[current] = mode[current] === false;
    update(current);
  });

  window.addEventListener('agent-series-theme', (event) => update(event.detail));
  window.addEventListener('resize', () => {
    if (!media.matches) {
      clearAll();
      bar.hidden = true;
      return;
    }
    update(current);
  });

  // The shell runs before this script, so apply the initial theme here too.
  update(document.documentElement.dataset.series || 'live');
})();
