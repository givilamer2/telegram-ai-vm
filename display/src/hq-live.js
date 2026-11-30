/* HQ · T3 Operations Office.
   The original HQ 3D headquarters remains the scene; its demo HUD is hidden and
   this read-only overlay shows real T3 projects/threads on top of it. */
(() => {
  'use strict';

  const TOKEN_KEY = 't3live.token';
  const token = (() => {
    const m = location.pathname.match(/\/d\/([0-9a-f]{64})\/?/);
    let t = m ? m[1] : '';
    try {
      if (!t) t = new URLSearchParams(location.search).get('token') || '';
      if (t) localStorage.setItem(TOKEN_KEY, t);
      else t = localStorage.getItem(TOKEN_KEY) || '';
    } catch (_) {}
    return t;
  })();
  const COLORS = ['#ffcf70', '#6fdcff', '#a8e063', '#ff8fc0', '#b99bff', '#ff9a62'];
  const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
  const fmt = n => Number(n || 0).toLocaleString('en-US');
  const clip = (s, n = 64) => {
    const v = String(s || '').replace(/\s+/g, ' ').trim();
    return v.length > n ? v.slice(0, n - 1) + '…' : v;
  };
  const projectColor = id => {
    let h = 0;
    for (const c of String(id || '')) h = (h * 31 + c.charCodeAt(0)) >>> 0;
    return COLORS[h % COLORS.length];
  };
  const status = t => {
    if ((t.pendingRequestCount || 0) > 0) return ['NEEDS YOU', '#ffb547'];
    return ({
      running: ['RUNNING', '#5fe3a1'],
      waiting: ['WAITING', '#ffb547'],
      queued: ['QUEUED', '#6fdcff'],
      starting: ['STARTING', '#6fdcff'],
      preparing: ['PREPARING', '#6fdcff'],
      completed: ['DONE', '#ffcf70'],
      failed: ['FAILED', '#ff5a4f'],
      cancelled: ['STOPPED', '#8a8175']
    })[t.status] || [String(t.status || 'IDLE').toUpperCase(), '#8a8175'];
  };

  let activeHost = null;
  let activeRoot = null;
  let data = null;
  let seq = 0;
  let lastFetch = 0;
  let fetching = false;

  const CSS = `
  #hqLive{position:absolute;inset:0;z-index:30;pointer-events:none;color:#f4ece0;
    font-family:"JetBrains Mono","Noto Sans SC",ui-monospace,Menlo,monospace;-webkit-font-smoothing:antialiased}
  #hqLive .hql-top{position:absolute;left:max(18px,env(safe-area-inset-left,0px));right:max(18px,env(safe-area-inset-right,0px));top:max(16px,env(safe-area-inset-top,0px));
    display:flex;align-items:flex-start;justify-content:space-between;gap:16px;text-shadow:0 2px 16px rgba(0,0,0,.9)}
  #hqLive .hql-kicker{font-size:10px;letter-spacing:.26em;color:#ffcf70;opacity:.9;white-space:nowrap}
  #hqLive .hql-title{margin-top:7px;font-family:"Syncopate","Archivo",system-ui,sans-serif;font-weight:700;font-size:34px;line-height:1;letter-spacing:.03em;color:#fff7e9}
  #hqLive .hql-title em{font-style:normal;font-family:"JetBrains Mono",ui-monospace,monospace;font-size:19px;letter-spacing:.12em;color:#ffcf70;margin-left:10px}
  #hqLive .hql-sub{margin-top:8px;font-size:10px;letter-spacing:.14em;color:#c8baa5;white-space:nowrap}
  #hqLive .hql-actions{display:flex;align-items:center;gap:8px;pointer-events:auto;flex:none}
  #hqLive .hql-live{display:inline-flex;align-items:center;gap:7px;padding:8px 10px;border:1px solid rgba(255,207,112,.28);
    background:rgba(14,10,7,.7);font-size:9px;letter-spacing:.16em;color:#d9cbb8;backdrop-filter:blur(8px)}
  #hqLive .hql-live i{width:6px;height:6px;border-radius:50%;background:#5fe3a1;box-shadow:0 0 8px #5fe3a1}
  #hqLive .hql-live.off i{background:#ff5a4f;box-shadow:0 0 8px #ff5a4f}
  #hqLive .hql-btn{appearance:none;font:600 10px/1 "JetBrains Mono",ui-monospace,monospace;letter-spacing:.14em;color:#f4ece0;
    background:rgba(14,10,7,.78);border:1px solid rgba(255,207,112,.34);padding:9px 11px;cursor:pointer;backdrop-filter:blur(8px)}
  #hqLive .hql-btn:hover{border-color:#ffcf70}
  #hqLive .hql-zoombar{position:absolute;right:max(18px,env(safe-area-inset-right,0px));top:50%;transform:translateY(-50%);display:flex;flex-direction:column;gap:6px;pointer-events:auto}
  #hqLive .hql-zoombar button{appearance:none;width:40px;height:40px;display:grid;place-items:center;font:500 21px/1 "JetBrains Mono",ui-monospace,monospace;color:#f4ece0;
    background:rgba(14,10,7,.78);border:1px solid rgba(255,207,112,.34);cursor:pointer;backdrop-filter:blur(8px);padding:0}
  #hqLive .hql-zoombar button:hover{border-color:#ffcf70;background:rgba(30,21,13,.9)}
  #hqLive .hql-zoombar button:active{transform:scale(.96)}
  #hqLive .hql-bottom{position:absolute;left:0;right:0;bottom:0;padding:58px max(18px,env(safe-area-inset-left,0px)) max(18px,env(safe-area-inset-bottom,0px));
    background:linear-gradient(0deg,rgba(8,6,4,.96) 0%,rgba(8,6,4,.82) 44%,rgba(8,6,4,.32) 76%,transparent 100%)}
  #hqLive .hql-now{display:flex;align-items:baseline;gap:10px;min-width:0;margin-bottom:12px;white-space:nowrap}
  #hqLive .hql-now span{min-width:0;overflow:hidden;text-overflow:ellipsis;font-size:12px;color:#ded2c0}
  #hqLive .hql-now b{flex:none;font-size:9px;letter-spacing:.12em}
  #hqLive .hql-now u{flex:none;text-decoration:none;font-size:9px;color:#8f8374}
  #hqLive .hql-stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;max-width:760px;margin-bottom:14px}
  #hqLive .hql-stats div{display:grid;gap:4px;min-width:0;border-top:1px solid rgba(255,226,186,.14);padding-top:8px}
  #hqLive .hql-stats span{font-size:9px;letter-spacing:.14em;color:#8f8374;white-space:nowrap}
  #hqLive .hql-stats b{font-size:24px;font-weight:700;line-height:1;color:#fff7e9;font-variant-numeric:tabular-nums}
  #hqLive .hql-ph{display:flex;align-items:baseline;gap:8px;margin-bottom:6px;font-size:9px;letter-spacing:.14em;color:#8f8374}
  #hqLive .hql-ph b{font-size:10px;color:#d9cbb8;letter-spacing:.06em}
  #hqLive .hql-projects{display:flex;gap:7px;overflow:hidden;max-width:1100px}
  #hqLive .hql-project{display:flex;align-items:center;gap:7px;min-width:0;max-width:260px;padding:7px 9px;border:1px solid rgba(255,226,186,.12);
    background:rgba(18,13,9,.55);white-space:nowrap}
  #hqLive .hql-project i{flex:none;width:5px;height:5px;border-radius:50%;box-shadow:0 0 7px currentColor}
  #hqLive .hql-project b{min-width:0;overflow:hidden;text-overflow:ellipsis;font-size:10px;font-weight:600;color:#e8ddcc}
  #hqLive .hql-project span{flex:none;font-size:9px;color:#8f8374}
  #hqLive .hql-hint{position:absolute;right:max(18px,env(safe-area-inset-right,0px));bottom:calc(max(18px,env(safe-area-inset-bottom,0px)) + 2px);
    font-size:8px;letter-spacing:.16em;color:#6f6559;text-align:right}
  @media (max-width:1100px){#hqLive .hql-hint{display:none}}
  @media (max-width:720px){
    #gl,#fx{transform:translateY(-4%) scale(1.32);transform-origin:50% 47%}
    #hqLive .hql-top{left:16px;right:16px;top:max(12px,env(safe-area-inset-top,0px))}
    #hqLive .hql-kicker{font-size:8px;letter-spacing:.2em}
    #hqLive .hql-title{font-size:24px;margin-top:6px}
    #hqLive .hql-title em{font-size:13px;margin-left:6px}
    #hqLive .hql-sub{font-size:8px;letter-spacing:.1em;margin-top:6px}
    #hqLive .hql-live{padding:7px 8px;font-size:8px}
    #hqLive .hql-btn{padding:8px;font-size:8px}
    #hqLive .hql-zoombar{right:16px;top:45%;gap:5px}
    #hqLive .hql-zoombar button{width:36px;height:36px;font-size:19px}
    #hqLive .hql-bottom{padding:44px 16px max(14px,env(safe-area-inset-bottom,0px))}
    #hqLive .hql-now{margin-bottom:10px}
    #hqLive .hql-now span{font-size:11px}
    #hqLive .hql-stats{gap:6px;margin-bottom:10px}
    #hqLive .hql-stats span{font-size:8px;letter-spacing:.1em}
    #hqLive .hql-stats b{font-size:19px}
    #hqLive .hql-projects{flex-wrap:wrap;overflow:visible;pointer-events:auto}
    #hqLive .hql-project{flex:1 1 150px;max-width:none;padding:6px 8px}
    #hqLive .hql-project b{font-size:9px}
    #hqLive .hql-hint{display:none}
  }
  #board,#mini,.labels,.tags,.bubs,.mdl,.tip,#tip,.toastx,.glfail{display:none!important}
  `;

  const HTML = `
  <div id="hqLive">
    <div class="hql-top">
      <div>
        <div class="hql-kicker">T3 · OPERATIONS</div>
        <div class="hql-title">HQ <em>OFFICE</em></div>
        <div class="hql-sub" id="hqlSub">LIVE PROJECTS &amp; THREADS</div>
      </div>
      <div class="hql-actions">
        <span class="hql-live" id="hqlLive"><i></i><b>SYNCING</b></span>
        <button class="hql-btn" type="button" id="hqlThemes">THEMES</button>
      </div>
    </div>
    <div class="hql-zoombar" aria-label="Office zoom controls">
      <button type="button" id="hqlZoomIn" aria-label="Zoom in" title="Zoom in">+</button>
      <button type="button" id="hqlZoomOut" aria-label="Zoom out" title="Zoom out">−</button>
    </div>
    <div class="hql-bottom">
      <div class="hql-now"><b id="hqlNowStatus">LIVE</b><u>NOW</u><span id="hqlNow">Connecting to T3…</span></div>
      <div class="hql-stats">
        <div><span>COMPLETED</span><b id="hqlDone">—</b></div>
        <div><span>RUNNING</span><b id="hqlRun">—</b></div>
        <div><span>NEEDS YOU</span><b id="hqlNeed">—</b></div>
        <div><span>THREADS</span><b id="hqlThreads">—</b></div>
      </div>
      <div class="hql-ph"><span>PROJECTS</span><b id="hqlProjCount">—</b></div>
      <div class="hql-projects" id="hqlProjects"></div>
      <div class="hql-hint">DRAG TO ORBIT · PINCH / WHEEL TO ZOOM</div>
    </div>
  </div>`;

  function install(sr) {
    const old = sr.getElementById('hqLive');
    if (old) old.remove();
    const oldCss = sr.getElementById('hqLiveCss');
    if (oldCss) oldCss.remove();
    const style = document.createElement('style');
    style.id = 'hqLiveCss';
    style.textContent = CSS;
    sr.appendChild(style);
    const wrap = document.createElement('div');
    wrap.innerHTML = HTML.trim();
    sr.appendChild(wrap.firstElementChild);
    const gl = sr.getElementById('gl');
    if (gl) gl.setAttribute('aria-label', 'T3 operations office. Drag to orbit, pinch or scroll to zoom. Double-tap left or right to switch pages.');
    const btn = sr.getElementById('hqlThemes');
    btn.addEventListener('click', () => {
      const pick = sr.querySelector('[data-series-pick]');
      if (pick) pick.click();
    });

    const glc = sr.getElementById('gl');
    const zoomBy = delta => {
      if (!glc) return;
      glc.dispatchEvent(new WheelEvent('wheel', {deltaY: delta, bubbles: true, cancelable: true}));
    };
    sr.getElementById('hqlZoomIn').addEventListener('click', () => zoomBy(-500));
    sr.getElementById('hqlZoomOut').addEventListener('click', () => zoomBy(500));

    // Two-finger pinch on the office canvas. The canvas's own pointer drag is
    // suppressed while pinching so the camera only zooms, not spins.
    if (glc) {
      let touchPointers = 0, pinching = false, pinchDist = 0;
      const dist = e => e.touches.length >= 2
        ? Math.hypot(e.touches[0].clientX - e.touches[1].clientX, e.touches[0].clientY - e.touches[1].clientY)
        : 0;
      sr.addEventListener('pointerdown', e => {
        if (e.pointerType !== 'touch') return;
        touchPointers++;
        if (touchPointers >= 2) { pinching = true; e.stopImmediatePropagation(); }
      }, true);
      sr.addEventListener('pointermove', e => {
        if (e.pointerType === 'touch' && pinching) e.stopImmediatePropagation();
      }, true);
      const release = e => {
        if (e.pointerType !== 'touch') return;
        touchPointers = Math.max(0, touchPointers - 1);
        if (pinching) e.stopImmediatePropagation();
        if (touchPointers === 0) pinching = false;
      };
      sr.addEventListener('pointerup', release, true);
      sr.addEventListener('pointercancel', release, true);

      glc.addEventListener('touchstart', e => {
        pinchDist = e.touches.length >= 2 ? dist(e) : 0;
      }, {passive: true, capture: true});
      glc.addEventListener('touchmove', e => {
        if (e.touches.length < 2) { pinchDist = 0; return; }
        e.preventDefault();
        const next = dist(e);
        if (!pinchDist || !next) { pinchDist = next; return; }
        const delta = -Math.log(next / pinchDist) * 850;
        pinchDist = next;
        glc.dispatchEvent(new WheelEvent('wheel', {deltaY: delta, bubbles: true, cancelable: true}));
      }, {passive: false, capture: true});
      glc.addEventListener('touchend', e => { if (e.touches.length < 2) pinchDist = 0; }, {passive: true, capture: true});
      glc.addEventListener('touchcancel', () => { pinchDist = 0; }, {passive: true, capture: true});
    }
    activeRoot = sr;
    render(sr);
  }

  function ensure() {
    if (document.documentElement.dataset.series !== 'hq') return false;
    const host = document.getElementById('host-hq');
    if (!host || !host.shadowRoot) return false;
    if (activeHost !== host || !host.shadowRoot.getElementById('hqLive')) {
      activeHost = host;
      install(host.shadowRoot);
    }
    activeRoot = host.shadowRoot;
    return true;
  }

  function headers() {
    const h = {accept: 'application/json'};
    if (token) h.authorization = 'Bearer ' + token;
    const initData = window.Telegram?.WebApp?.initData;
    if (initData) h['x-telegram-init-data'] = initData;
    return h;
  }

  async function load() {
    if (fetching) return;
    fetching = true;
    const my = ++seq;
    try {
      const r = await fetch('/api/snapshot', {headers: headers(), cache: 'no-store', credentials: 'same-origin'});
      if (!r.ok) throw new Error(r.status === 401 ? 'PAIRING REQUIRED' : 'T3 API ' + r.status);
      const snap = await r.json();
      if (my !== seq) return;
      data = snap;
      if (activeRoot) render(activeRoot);
    } catch (e) {
      if (activeRoot) {
        const live = activeRoot.getElementById('hqlLive');
        if (live) live.classList.add('off');
        const b = live && live.querySelector('b');
        if (b) b.textContent = 'NO SIGNAL';
        const now = activeRoot.getElementById('hqlNow');
        if (now) now.textContent = e.message || 'T3 API unavailable';
        const ns = activeRoot.getElementById('hqlNowStatus');
        if (ns) { ns.textContent = 'OFFLINE'; ns.style.color = '#ff5a4f'; }
      }
    } finally {
      fetching = false;
      lastFetch = Date.now();
    }
  }

  function render(sr) {
    const live = sr.getElementById('hqlLive');
    if (!data) {
      if (live) live.classList.remove('off');
      const b = live && live.querySelector('b');
      if (b) b.textContent = 'SYNCING';
      return;
    }
    const threads = Array.isArray(data.threads) ? data.threads : [];
    const projects = Array.isArray(data.projects) ? data.projects : [];
    const t = data.totals || {};
    const done = threads.filter(x => x.status === 'completed').length;
    const running = t.running || threads.filter(x => x.status === 'running').length;
    const needs = t.needsInput || 0;
    const total = t.threads || threads.length;
    const set = (id, v) => { const el = sr.getElementById(id); if (el) el.textContent = v; };
    set('hqlDone', fmt(done)); set('hqlRun', fmt(running)); set('hqlNeed', fmt(needs)); set('hqlThreads', fmt(total));
    set('hqlProjCount', `${projects.length} · ${t.environments || 1} ENV`);
    set('hqlSub', `LIVE T3 DATA · ${projects.length} PROJECTS · ${total} THREADS`);
    const liveB = live && live.querySelector('b');
    if (liveB) liveB.textContent = 'LIVE';
    if (live) live.classList.remove('off');

    const recent = threads.slice().sort((a, b) => {
      const rank = x => (x.pendingRequestCount || 0) > 0 ? 0 : x.status === 'waiting' ? 1 : x.status === 'running' ? 2 : 3;
      return rank(a) - rank(b) || (Date.parse(b.updatedAt) || 0) - (Date.parse(a.updatedAt) || 0);
    });
    const now = recent.find(x => ['running', 'waiting', 'queued', 'starting', 'preparing'].includes(x.status) || (x.pendingRequestCount || 0) > 0);
    const ns = sr.getElementById('hqlNowStatus');
    const nt = sr.getElementById('hqlNow');
    if (now) {
      const st = status(now);
      if (ns) { ns.textContent = st[0]; ns.style.color = st[1]; }
      if (nt) nt.textContent = clip(now.title || 'Untitled thread', 84);
    } else {
      if (ns) { ns.textContent = 'IDLE'; ns.style.color = '#8f8374'; }
      if (nt) nt.textContent = 'No active thread right now';
    }

    const list = sr.getElementById('hqlProjects');
    if (list) {
      list.innerHTML = projects.slice(0, 6).map((p, i) => {
        const c = projectColor(p.id);
        const active = p.activeCount || 0;
        return `<div class="hql-project"><i style="color:${c};background:${c}"></i><b>${esc(clip(p.title || 'Project', 28))}</b><span>${fmt(p.threadCount || 0)} threads${active ? ' · ' + fmt(active) + ' active' : ''}</span></div>`;
      }).join('') || '<div class="hql-project"><b>No projects</b></div>';
    }
  }

  function tick() {
    if (ensure() && !fetching && Date.now() - lastFetch > 5500) load();
  }

  document.addEventListener('DOMContentLoaded', tick);
  window.addEventListener('agent-series-theme', e => {
    if (e.detail === 'hq') {
      ensure();
      load();
    }
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden && document.documentElement.dataset.series === 'hq') { ensure(); load(); } });
  tick();
  setInterval(tick, 1000);
})();
