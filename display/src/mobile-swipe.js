  // Quick double-tap changes pages: left half goes back, right half goes
  // forward. Buttons, links, form controls, an open picker, and an open drawer
  // are left alone. The canvas is included, so double-tapping the neural ring
  // works without stealing one-finger orbit/pinch gestures.
  let tapStart = null;
  let lastTap = null;
  let suppressClickUntil = 0;
  function doubleTapBlocked(target) {
    if (!picker.hidden) return true;
    const path = target && target.composedPath ? target.composedPath() : [target];
    for (const node of path) {
      if (!node || node.nodeType !== 1) continue;
      const tag = node.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'BUTTON' || tag === 'A') return true;
      if (node.hasAttribute && node.hasAttribute('data-no-double-tap')) return true;
      if (node.classList && node.classList.contains('drawer') && !node.hidden) return true;
    }
    return false;
  }
  document.addEventListener('touchstart', (event) => {
    if (event.touches.length !== 1) {
      tapStart = null;
      return;
    }
    const touch = event.touches[0];
    tapStart = { x: touch.clientX, y: touch.clientY, at: performance.now() };
  }, { passive: true, capture: true });
  document.addEventListener('touchend', (event) => {
    if (!tapStart) return;
    const start = tapStart;
    tapStart = null;
    if (event.changedTouches.length !== 1) {
      lastTap = null;
      return;
    }
    const touch = event.changedTouches[0];
    const dx = touch.clientX - start.x;
    const dy = touch.clientY - start.y;
    const elapsed = performance.now() - start.at;
    if (elapsed > 280 || Math.hypot(dx, dy) > 14 || doubleTapBlocked(event.target)) {
      lastTap = null;
      return;
    }
    const now = performance.now();
    if (lastTap && now - lastTap.at < 350 && Math.hypot(touch.clientX - lastTap.x, touch.clientY - lastTap.y) < 36) {
      lastTap = null;
      suppressClickUntil = now + 450;
      const index = ORDER.indexOf(cur);
      if (index < 0) return;
      const direction = touch.clientX < window.innerWidth / 2 ? -1 : 1;
      show(ORDER[(index + direction + ORDER.length) % ORDER.length]);
    } else {
      lastTap = { x: touch.clientX, y: touch.clientY, at: now };
    }
  }, { passive: true, capture: true });
  document.addEventListener('touchcancel', () => { tapStart = null; lastTap = null; }, { passive: true, capture: true });
  document.addEventListener('click', (event) => {
    if (performance.now() >= suppressClickUntil) return;
    event.preventDefault();
    event.stopPropagation();
    suppressClickUntil = 0;
  }, true);
