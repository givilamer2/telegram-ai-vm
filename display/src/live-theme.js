/* ===== LIVE · T3 tactical board =====
   Mounted by the agent-display shell. Reads /api/snapshot and /api/thread from
   the display server; no simulated values are shown in this theme. */
function mountLive(host, SR) {
  'use strict';

  const $ = (id) => SR.getElementById(id);
  const board = $('lBoard');
  const TOKEN_KEY = 't3live.token';
  const POLL_MS = 5000;
  const ACTIVE = new Set(['running', 'waiting', 'queued', 'starting', 'preparing']);
  const STATUS = {
    running:    ['RUNNING',    'var(--green)'],
    waiting:    ['WAITING',    'var(--amber)'],
    queued:     ['QUEUED',     'var(--blue)'],
    starting:   ['STARTING',   'var(--blue)'],
    preparing:  ['PREPARING',  'var(--violet)'],
    completed:  ['DONE',       'var(--cyan)'],
    failed:     ['FAILED',     'var(--red)'],
    interrupted:['STOPPED',    'var(--red)'],
    cancelled:  ['CANCELLED',  'var(--mute)'],
    rolled_back:['ROLLED BACK','var(--red)'],
    idle:       ['IDLE',       'var(--dim)']
  };
  const PALETTE = ['var(--cyan)', 'var(--green)', 'var(--violet)', 'var(--pink)', 'var(--amber)', 'var(--blue)'];

  let token = '';
  let data = null;
  let error = null;
  let loading = false;
  let timer = null;
  let clockTimer = null;
  let loadSeq = 0;
  let detailSeq = 0;
  let drawerOpen = false;

  function readToken() {
    try {
      const m = location.pathname.match(/^\/d\/([^/]+)/);
      if (m) return decodeURIComponent(m[1]);
    } catch { /* file:// or restricted webview */ }
    try {
      const q = new URLSearchParams(location.search).get('token');
      if (q) return q;
    } catch { /* ignore */ }
    try { return localStorage.getItem(TOKEN_KEY) || sessionStorage.getItem(TOKEN_KEY) || ''; } catch { return ''; }
  }

  token = readToken();
  if (token) {
    try { localStorage.setItem(TOKEN_KEY, token); } catch { /* storage may be blocked */ }
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function statusInfo(value) {
    const [label, color] = STATUS[value] || [String(value || 'UNKNOWN').toUpperCase(), 'var(--dim)'];
    return { label, color };
  }

  function projectColor(id) {
    let h = 0;
    for (const ch of String(id || '')) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
    return PALETTE[h % PALETTE.length];
  }

  function fmtNum(n) {
    const v = Number(n) || 0;
    if (v >= 1e6) return (v / 1e6).toFixed(1).replace(/\.0$/, '') + 'm';
    if (v >= 1e4) return Math.round(v / 1e3) + 'k';
    if (v >= 1e3) return (v / 1e3).toFixed(1).replace(/\.0$/, '') + 'k';
    return String(v);
  }

  function ago(iso) {
    const t = Date.parse(iso);
    if (!Number.isFinite(t)) return '--';
    const s = Math.max(0, Math.round((Date.now() - t) / 1000));
    if (s < 5) return 'now';
    if (s < 60) return s + 's';
    const m = Math.floor(s / 60);
    if (m < 60) return m + 'm';
    const h = Math.floor(m / 60);
    if (h < 24) return h + 'h';
    return Math.floor(h / 24) + 'd';
  }

  function clockTime(iso) {
    if (!iso) return '--:--';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '--:--';
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  }

  function displayModel(model) {
    if (!model) return 'MODEL UNKNOWN';
    let m = String(model);
    const slash = m.lastIndexOf('/');
    if (slash >= 0 && slash < m.length - 1) m = m.slice(slash + 1);
    m = m.replace(/_/g, ' ').trim();
    return m.length > 42 ? m.slice(0, 41) + '…' : m;
  }

  function projectName(thread) {
    if (thread.projectTitle) return thread.projectTitle;
    if (data && Array.isArray(data.projects)) {
      const project = data.projects.find(item => item.id === thread.projectId);
      if (project && project.title) return project.title;
    }
    return thread.projectId ? String(thread.projectId).slice(0, 8) : 'No project';
  }

  function cleanText(text) {
    return String(text)
      .replace(/```[\w-]*\n?/g, '')
      .replace(/`([^`]+)`/g, '$1')
      .replace(/\*\*([^*]+)\*\*/g, '$1')
      .replace(/__([^_]+)__/g, '$1')
      .replace(/~~([^~]+)~~/g, '$1')
      .replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g, '$1 ($2)')
      .replace(/^#{1,6}\s+/gm, '')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  function setLink(text, mode) {
    const link = $('lLink');
    link.className = 'link' + (mode ? ' ' + mode : '');
    $('lLinkText').textContent = text;
  }

  function emptyBox(title, detail, withRadar) {
    const box = el('div', 'empty');
    if (withRadar) box.append(el('div', 'radar'));
    box.append(el('div', 'big', title));
    if (detail) box.append(el('span', '', detail));
    return box;
  }

  async function api(path) {
    const headers = { accept: 'application/json' };
    if (token) headers.authorization = 'Bearer ' + token;
    const tg = window.Telegram && window.Telegram.WebApp;
    if (tg && tg.initData) headers['x-telegram-init-data'] = tg.initData;

    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch(path, {
        headers,
        cache: 'no-store',
        credentials: 'same-origin',
        signal: controller.signal
      });
      if (!response.ok) {
        let detail = '';
        try { detail = (await response.json()).error || ''; } catch { /* not JSON */ }
        const err = new Error(detail || ('HTTP ' + response.status));
        err.code = response.status;
        throw err;
      }
      return await response.json();
    } catch (err) {
      if (err && err.name === 'AbortError') {
        const timeoutErr = new Error('T3 did not answer in time');
        timeoutErr.code = 0;
        throw timeoutErr;
      }
      throw err;
    } finally {
      clearTimeout(timeout);
    }
  }

  function normalize(snapshot) {
    const out = snapshot && typeof snapshot === 'object' ? snapshot : {};
    out.generatedAt = out.generatedAt || new Date().toISOString();
    out.environments = Array.isArray(out.environments) ? out.environments : [];
    out.projects = Array.isArray(out.projects) ? out.projects : [];
    out.threads = Array.isArray(out.threads) ? out.threads : [];
    out.totals = out.totals || {};
    for (const key of ['environments', 'projects', 'threads', 'running', 'waiting', 'needsInput', 'openPRs']) {
      out.totals[key] = Number(out.totals[key]) || 0;
    }
    return out;
  }

  function renderMetrics(d) {
    const hostEl = $('lMetrics');
    const tiles = [
      ['RUNNING', d.totals.running, 'agents executing now', 'var(--green)'],
      ['NEEDS YOU', d.totals.needsInput, d.totals.needsInput ? 'approvals or blocked waits' : 'nothing waiting on you', d.totals.needsInput ? 'var(--amber)' : 'var(--mute)'],
      ['OPEN PRs', d.totals.openPRs, 'across active threads', 'var(--cyan)'],
      ['ENVIRONMENTS', d.totals.environments, d.totals.projects + ' projects · ' + d.totals.threads + ' threads', 'var(--violet)']
    ];
    hostEl.replaceChildren();
    for (const [label, value, sub, tone] of tiles) {
      const card = el('div', 'metric');
      card.style.setProperty('--tone', tone);
      card.append(el('div', 'label', label));
      card.append(el('div', 'value', fmtNum(value)));
      card.append(el('div', 'sub', sub));
      card.append(el('div', 'bar'));
      hostEl.append(card);
    }
  }

  function threadRank(thread) {
    if (thread.pendingRequestCount > 0) return 0;
    if (thread.status === 'waiting') return 1;
    if (thread.status === 'running') return 2;
    if (thread.status === 'queued' || thread.status === 'starting' || thread.status === 'preparing') return 3;
    return 4;
  }

  function threadCard(thread) {
    const st = statusInfo(thread.status);
    const card = el('article', 'thread');
    card.dataset.status = thread.status || 'idle';
    card.dataset.threadId = thread.threadId;
    card.dataset.envId = thread.environmentId || '';
    card.style.setProperty('--st', st.color);
    card.tabIndex = 0;
    card.setAttribute('role', 'button');
    card.setAttribute('aria-label', (thread.title || 'Thread') + ' · ' + st.label);
    if (!ACTIVE.has(thread.status) && !thread.pendingRequestCount) card.classList.add('recent');

    card.append(el('span', 'rail'));
    card.append(el('span', 'stripe'));

    const main = el('div', 'th-main');
    const top = el('div', 'th-top');
    const badge = el('span', 'badge', st.label);
    if (thread.pendingRequestCount > 0) badge.className = 'badge needs hot';
    top.append(badge);
    top.append(el('span', 'th-time', ago(thread.updatedAt)));
    main.append(top);

    main.append(el('h3', '', thread.title || 'Untitled thread'));

    const sub = el('div', 'th-sub');
    const projectChip = el('span', 'chip');
    const dot = el('span', 'pdot');
    dot.style.setProperty('--pc', projectColor(thread.projectId));
    projectChip.append(dot, document.createTextNode(projectName(thread)));
    sub.append(projectChip);
    sub.append(el('span', 'chip', thread.environmentLabel || 'local'));
    sub.append(el('span', 'chip model', displayModel(thread.model)));
    main.append(sub);

    const foot = el('div', 'th-foot');
    foot.append(el('span', '', fmtNum(thread.itemCount) + ' ITEMS'));
    if (thread.runCount) foot.append(el('span', '', fmtNum(thread.runCount) + ' RUNS'));
    if (thread.branch) foot.append(el('span', '', thread.branch));
    if (thread.pendingRequestCount > 0) foot.append(el('span', 'chip needs hot', '! ' + thread.pendingRequestCount + ' APPROVAL'));
    if (thread.queuedMessages > 0) foot.append(el('span', 'chip', thread.queuedMessages + ' QUEUED'));
    if (thread.openPullRequests > 0) foot.append(el('span', 'chip pr', 'PR ' + thread.openPullRequests));
    if (thread.blockedOnThreadWait) foot.append(el('span', 'chip needs', 'THREAD WAIT'));
    foot.append(el('span', 'go', 'VIEW →'));
    main.append(foot);
    card.append(main);
    return card;
  }

  function renderThreads(d) {
    const hostEl = $('lThreads');
    const ordered = [...d.threads].sort((a, b) => {
      return threadRank(a) - threadRank(b) || (Date.parse(b.updatedAt) || 0) - (Date.parse(a.updatedAt) || 0);
    });
    const active = ordered.filter(t => ACTIVE.has(t.status) || t.pendingRequestCount > 0);
    const recent = ordered.filter(t => !ACTIVE.has(t.status) && !t.pendingRequestCount).slice(0, Math.max(0, 10 - active.length));
    const shown = [...active, ...recent].slice(0, 12);

    $('lActiveCount').textContent = active.length + ' ACTIVE';
    $('lThreadHint').textContent = recent.length ? '+' + recent.length + ' RECENT' : '';
    hostEl.replaceChildren();
    if (!shown.length) {
      hostEl.append(emptyBox('NO THREADS', 'T3 has no threads in this environment yet.', true));
      return;
    }
    for (const thread of shown) hostEl.append(threadCard(thread));
  }

  function renderEnvironments(d) {
    const hostEl = $('lEnvs');
    hostEl.replaceChildren();
    $('lEnvCount').textContent = String(d.environments.length);

    if (!d.environments.length) {
      hostEl.append(emptyBox('NO ENVIRONMENT', 'The T3 MCP credential answered, but no environment identity was returned.'));
      $('lEnvHint').textContent = '';
      return;
    }

    for (const env of d.environments) {
      const card = el('div', 'env');
      const head = el('div', 'env-h');
      head.append(el('span', 'dot ' + (env.reachable ? 'ok' : 'off')));
      head.append(el('b', '', env.label || 'environment'));
      head.append(el('span', 'tag', env.local ? 'LOCAL' : 'LINKED'));
      card.append(head);

      const platform = env.platform || {};
      const meta = [platform.os, platform.arch, env.serverVersion ? 'v' + env.serverVersion : ''].filter(Boolean).join(' · ');
      card.append(el('div', 'env-meta', env.reachable ? meta : (env.error || 'unreachable')));

      const counts = env.counts || {};
      const stats = el('div', 'env-stats');
      for (const [value, label] of [[counts.projects, 'PROJECTS'], [counts.threads, 'THREADS'], [counts.running, 'RUNNING']]) {
        const item = el('span');
        item.append(el('b', '', fmtNum(value)));
        item.append(document.createTextNode(label));
        stats.append(item);
      }
      card.append(stats);
      hostEl.append(card);
    }

    const hint = $('lEnvHint');
    hint.replaceChildren();
    if (d.environments.length === 1) {
      hint.append(document.createTextNode('LINK MORE: '));
      hint.append(el('code', '', 't3 environment link <url> --pairing-code <code>'));
    } else {
      hint.textContent = 'ALL LINKED ENVIRONMENTS';
    }
  }

  function renderProjects(d) {
    const hostEl = $('lProjects');
    hostEl.replaceChildren();
    $('lProjectCount').textContent = String(d.projects.length);
    if (!d.projects.length) {
      hostEl.append(emptyBox('NO PROJECTS', 'Register a project in T3 to see it here.'));
      return;
    }

    const projects = [...d.projects].sort((a, b) => {
      return (b.activeCount || 0) - (a.activeCount || 0) ||
        (b.threadCount || 0) - (a.threadCount || 0) ||
        String(a.title || '').localeCompare(String(b.title || ''));
    }).slice(0, 10);

    for (const project of projects) {
      const card = el('div', 'proj');
      const head = el('div', 'proj-h');
      const dot = el('span', 'pc');
      dot.style.setProperty('--pc', projectColor(project.id));
      head.append(dot, el('b', '', project.title || 'Untitled project'));
      head.append(el('span', 'n', (project.activeCount || 0) + ' ACTIVE'));
      card.append(head);

      const repo = project.repository || project.workspaceRoot || '';
      card.append(el('div', 'proj-repo', repo));

      const total = Number(project.threadCount) || 0;
      const counts = project.statusCounts || {};
      const bar = el('div', 'proj-bar');
      for (const [key, cls] of [['running', ''], ['waiting', 'wait'], ['completed', 'done'], ['failed', 'fail']]) {
        const n = Number(counts[key]) || 0;
        if (!n || !total) continue;
        const seg = el('i', cls);
        seg.style.width = Math.max(1, (n / total) * 100) + '%';
        seg.title = n + ' ' + key;
        bar.append(seg);
      }
      card.append(bar);

      const meta = el('div', 'proj-meta');
      const left = el('span');
      left.append(el('b', '', fmtNum(total)));
      left.append(document.createTextNode(' THREADS'));
      meta.append(left, el('span', '', 'UPDATED ' + ago(project.updatedAt).toUpperCase()));
      card.append(meta);
      hostEl.append(card);
    }
  }

  function renderFeed(d) {
    const hostEl = $('lFeed');
    hostEl.replaceChildren();
    $('lFeedCount').textContent = String(d.threads.length);
    const rows = [...d.threads]
      .sort((a, b) => (Date.parse(b.updatedAt) || 0) - (Date.parse(a.updatedAt) || 0))
      .slice(0, 10);
    if (!rows.length) {
      hostEl.append(emptyBox('NO ACTIVITY', 'Thread updates will appear here.'));
      return;
    }
    for (const thread of rows) {
      const st = statusInfo(thread.status);
      const row = el('div', 'feed-row');
      row.dataset.threadId = thread.threadId;
      row.dataset.envId = thread.environmentId || '';
      row.tabIndex = 0;
      row.setAttribute('role', 'button');
      row.append(el('span', 'feed-t', clockTime(thread.updatedAt)));
      const dot = el('span', 'feed-dot');
      dot.style.setProperty('--st', st.color);
      row.append(dot);
      row.append(el('span', 'feed-title', thread.title || 'Untitled thread'));
      row.append(el('span', 'feed-meta', (thread.environmentLabel || 'local') + ' · ' + projectName(thread) + ' · ' + st.label));
      hostEl.append(row);
    }
  }

  function render() {
    if (!data) return;
    $('lPair').hidden = true;
    board.classList.remove('stale');
    $('lStale').hidden = true;
    renderMetrics(data);
    renderThreads(data);
    renderEnvironments(data);
    renderProjects(data);
    renderFeed(data);
    $('lSync').textContent = 'SYNC ' + clockTime(data.generatedAt);
    $('lScope').textContent = data.totals.environments + ' ENV · ' + data.totals.projects + ' PROJECTS · ' + data.totals.threads + ' THREADS';
    $('lFootScope').textContent = data.totals.environments === 1 ? '1 ENVIRONMENT' : data.totals.environments + ' ENVIRONMENTS';
    $('lTicker').textContent = 'READ-ONLY';
  }

  function renderPairing() {
    $('lPair').hidden = false;
    $('lMetrics').replaceChildren();
    $('lThreads').replaceChildren(emptyBox('PAIRING REQUIRED', 'Open this board from the bot menu, or paste the board token above.', false));
    $('lEnvs').replaceChildren(emptyBox('NO ACCESS', 'A valid board token is required.'));
    $('lProjects').replaceChildren(emptyBox('NO ACCESS', 'A valid board token is required.'));
    $('lFeed').replaceChildren(emptyBox('NO ACCESS', 'A valid board token is required.'));
    $('lActiveCount').textContent = '0 ACTIVE';
    $('lEnvCount').textContent = '0';
    $('lProjectCount').textContent = '0';
    $('lFeedCount').textContent = '0';
    $('lSync').textContent = 'SYNC --';
    $('lScope').textContent = 'PAIRING REQUIRED';
    $('lFootScope').textContent = 'NO ACCESS';
    $('lTicker').textContent = 'READ-ONLY';
    $('lStale').hidden = true;
    setLink('PAIRING REQUIRED', 'warn');
    board.classList.remove('stale');
  }

  function renderNoSignal(err) {
    $('lPair').hidden = true;
    $('lMetrics').replaceChildren();
    const message = err && err.message ? err.message : 'T3 MCP did not answer';
    $('lThreads').replaceChildren(emptyBox('NO SIGNAL', message, true));
    $('lEnvs').replaceChildren(emptyBox('NO SIGNAL', 'Check the T3 MCP token and server.'));
    $('lProjects').replaceChildren(emptyBox('NO SIGNAL', 'Check the T3 MCP token and server.'));
    $('lFeed').replaceChildren(emptyBox('NO SIGNAL', 'Retrying automatically.'));
    $('lActiveCount').textContent = '0 ACTIVE';
    $('lEnvCount').textContent = '0';
    $('lProjectCount').textContent = '0';
    $('lFeedCount').textContent = '0';
    $('lSync').textContent = 'SYNC --';
    $('lScope').textContent = 'T3 MCP UNREACHABLE';
    $('lFootScope').textContent = 'NO SIGNAL';
    $('lTicker').textContent = 'RETRYING';
    $('lStale').hidden = true;
    setLink('NO SIGNAL', 'err');
    board.classList.remove('stale');
  }

  function renderStale(err) {
    board.classList.add('stale');
    $('lStale').hidden = false;
    $('lTicker').textContent = 'RETRYING';
    setLink('LINK LOST', 'err');
    if (err && err.message) $('lStale').title = err.message;
  }

  async function load(manual) {
    if (loading) return;
    loading = true;
    const seq = ++loadSeq;
    setLink('SYNCING', '');
    if (manual) $('lRefresh').classList.add('spin');
    try {
      const snapshot = normalize(await api('/api/snapshot'));
      if (seq !== loadSeq) return;
      data = snapshot;
      error = null;
      render();
      setLink('LINK ACTIVE', 'ok');
    } catch (err) {
      if (seq !== loadSeq) return;
      error = err;
      if (err.code === 401) {
        renderPairing();
      } else if (!data) {
        renderNoSignal(err);
      } else {
        renderStale(err);
      }
    } finally {
      if (seq === loadSeq) loading = false;
      if (manual) $('lRefresh').classList.remove('spin');
    }
  }

  function renderDrawer(detail) {
    const thread = detail.thread || {};
    const st = statusInfo(thread.status);
    const metaParts = [thread.environmentLabel || detail.environmentLabel || 'local', projectName(thread), st.label];
    $('lDrawerMeta').textContent = metaParts.filter(Boolean).join(' · ').toUpperCase();
    $('lDrawerTitle').textContent = thread.title || 'Untitled thread';

    const body = $('lDrawerBody');
    body.replaceChildren();

    const stats = el('div', 'dstats');
    const statPairs = [
      ['MODEL', displayModel(thread.model)],
      ['RUNTIME', thread.runtimeMode || '--'],
      ['BRANCH', thread.branch || '--'],
      ['ITEMS', fmtNum(thread.itemCount) + ' / ' + fmtNum(thread.runCount) + ' runs']
    ];
    for (const [label, value] of statPairs) {
      const item = el('div', 'dstat');
      item.append(el('small', '', label));
      item.append(el('b', '', value));
      stats.append(item);
    }
    body.append(stats);

    const pending = detail.pendingRequestIds || [];
    if (pending.length) {
      const notice = el('div', 'dnotice', '! ' + pending.length + ' pending request' + (pending.length === 1 ? '' : 's') + ' — T3 is waiting for you.');
      body.append(notice);
    }
    if (thread.blockedOnThreadWait) {
      body.append(el('div', 'dnotice', 'This thread is blocked on another thread.'));
    }

    const queue = detail.queue || [];
    if (queue.length) {
      const notice = el('div', 'dnotice', queue.length + ' queued message' + (queue.length === 1 ? '' : 's') + ' behind the current turn.');
      body.append(notice);
    }

    const items = Array.isArray(detail.items) ? [...detail.items] : [];
    items.sort((a, b) => (a.position || 0) - (b.position || 0));
    if (!items.length) {
      body.append(el('div', 'drawer-empty', 'No readable messages in this window.'));
      return;
    }

    for (const item of items) {
      if (!item.text) continue;
      const role = item.createdBy === 'user' ? 'user' : 'agent';
      const msg = el('div', 'msg ' + role);
      const head = el('div', 'msg-h');
      head.append(el('span', 'role ' + role, role === 'user' ? 'YOU' : 'AGENT'));
      if (item.type) head.append(el('b', '', String(item.type).replace(/_/g, ' ').toUpperCase()));
      head.append(el('span', '', clockTime(item.updatedAt)));
      msg.append(head);
      msg.append(el('p', '', cleanText(item.text)));
      body.append(msg);
    }
  }

  async function openDrawer(environmentId, threadId) {
    if (!threadId) return;
    const seq = ++detailSeq;
    drawerOpen = true;
    $('lDrawer').hidden = false;
    $('lDrawerMeta').textContent = 'READING T3';
    $('lDrawerTitle').textContent = 'THREAD';
    $('lDrawerBody').replaceChildren(el('div', 'drawer-empty', 'LOADING…'));
    board.style.overflow = 'hidden';

    try {
      const params = new URLSearchParams({ threadId });
      if (environmentId) params.set('environmentId', environmentId);
      const detail = await api('/api/thread?' + params.toString());
      if (seq !== detailSeq) return;
      renderDrawer(detail);
    } catch (err) {
      if (seq !== detailSeq) return;
      $('lDrawerMeta').textContent = 'THREAD ERROR';
      $('lDrawerBody').replaceChildren(emptyBox('NO DETAIL', err && err.message ? err.message : 'Could not read this thread.'));
    }
  }

  function closeDrawer() {
    drawerOpen = false;
    detailSeq++;
    $('lDrawer').hidden = true;
    board.style.overflow = '';
  }

  function tickClock() {
    if (host.hidden) return;
    const now = new Date();
    $('lClock').textContent = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
    $('lDate').textContent = now.toLocaleDateString([], { month: '2-digit', day: '2-digit' }).replace('/', '.');
  }

  function start() {
    const tg = window.Telegram && window.Telegram.WebApp;
    if (tg) {
      try { tg.ready(); } catch { /* older client */ }
      try { tg.expand(); } catch { /* older client */ }
      try { tg.setHeaderColor('#04070a'); } catch { /* desktop web */ }
      try { tg.setBackgroundColor('#04070a'); } catch { /* desktop web */ }
      try { if (tg.disableVerticalSwipes) tg.disableVerticalSwipes(); } catch { /* optional API */ }
    }

    $('lRefresh').addEventListener('click', () => load(true));
    $('lPairForm').addEventListener('submit', (event) => {
      event.preventDefault();
      const value = $('lPairInput').value.trim();
      if (!value) return;
      token = value;
      try { localStorage.setItem(TOKEN_KEY, value); } catch { /* ignore */ }
      $('lPair').hidden = true;
      load(true);
    });

    $('lDrawerX').addEventListener('click', closeDrawer);
    $('lDrawerScrim').addEventListener('click', closeDrawer);
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && drawerOpen) closeDrawer();
    });

    $('lThreads').addEventListener('click', (event) => {
      const card = event.target.closest('.thread');
      if (card) openDrawer(card.dataset.envId, card.dataset.threadId);
    });
    $('lThreads').addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      const card = event.target.closest('.thread');
      if (!card) return;
      event.preventDefault();
      openDrawer(card.dataset.envId, card.dataset.threadId);
    });

    $('lFeed').addEventListener('click', (event) => {
      const row = event.target.closest('.feed-row');
      if (row) openDrawer(row.dataset.envId, row.dataset.threadId);
    });
    $('lFeed').addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      const row = event.target.closest('.feed-row');
      if (!row) return;
      event.preventDefault();
      openDrawer(row.dataset.envId, row.dataset.threadId);
    });

    tickClock();
    clockTimer = setInterval(tickClock, 1000);
    load(false);
    timer = setInterval(() => {
      if (document.hidden || host.hidden) return;
      load(false);
    }, POLL_MS);
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && !host.hidden) load(false);
    });
  }

  start();
}
