/* ===== LIVE T3 ADAPTER (patched into the original NEURAL RING) =====
   Keeps the existing Three.js ring, HUD and interaction. It replaces the
   simulated workload with real T3 projects/threads and real status pulses. */

const LIVE_TOKEN = (() => {
  const m = location.pathname.match(/\/d\/([0-9a-f]{64})\/?/);
  let t = m ? m[1] : '';
  try {
    if (!t) t = new URLSearchParams(location.search).get('token') || '';
    if (t) localStorage.setItem('t3live.token', t);
    else t = localStorage.getItem('t3live.token') || '';
  } catch (_) {}
  return t;
})();

const LIVE_COLORS = ['#45e6f5', '#2fd27a', '#a774ff', '#ff5cae', '#ffd23f', '#3b7cff'];
const LIVE_STATUS = {
  running:   {label: 'RUNNING',   color: '#3ce69a', prog: .55},
  waiting:   {label: 'WAITING',   color: '#ffb547', prog: .30},
  queued:    {label: 'QUEUED',    color: '#45e6f5', prog: .20},
  starting:  {label: 'STARTING',  color: '#45e6f5', prog: .25},
  preparing: {label: 'PREPARING', color: '#45e6f5', prog: .20},
  completed: {label: 'DONE',      color: '#a6f1ff', prog: 1},
  failed:    {label: 'FAILED',    color: '#ff4d5e', prog: .90},
  cancelled: {label: 'STOPPED',   color: '#8a94a6', prog: 1}
};
const liveStatus = t => {
  if ((t.pendingRequestCount || 0) > 0) return {label: 'NEEDS YOU', color: '#ffb547', prog: .35};
  return LIVE_STATUS[t.status] || {label: String(t.status || 'IDLE').toUpperCase(), color: '#8a94a6', prog: .2};
};
const liveRank = t => {
  if ((t.pendingRequestCount || 0) > 0) return 0;
  if (t.status === 'waiting') return 1;
  if (t.status === 'running') return 2;
  if (['queued', 'starting', 'preparing'].includes(t.status)) return 3;
  return 4;
};
const liveProjectColor = id => {
  let h = 0;
  for (const ch of String(id || '')) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return LIVE_COLORS[h % LIVE_COLORS.length];
};
const liveClip = (s, n = 46) => {
  const v = String(s || '').replace(/\s+/g, ' ').trim();
  return v.length > n ? v.slice(0, n - 1) + '…' : v;
};

let liveData = null;
let liveSlots = new Map();
let liveProjects = new Map();
let liveThreads = new Map();
let liveRunning = 0;
let liveWaiting = 0;
let liveNeeds = 0;
let liveDone = 0;
let livePulseAcc = 0;

function liveTokenHeaders() {
  const headers = {accept: 'application/json'};
  if (LIVE_TOKEN) headers.authorization = 'Bearer ' + LIVE_TOKEN;
  const initData = window.Telegram?.WebApp?.initData;
  if (initData) headers['x-telegram-init-data'] = initData;
  return headers;
}

async function liveFetchSnapshot() {
  const r = await fetch('/api/snapshot', {headers: liveTokenHeaders(), cache: 'no-store', credentials: 'same-origin'});
  if (!r.ok) {
    if (r.status === 401) throw new Error('PAIRING REQUIRED · open this board from Telegram');
    throw new Error(`T3 API ${r.status}`);
  }
  return r.json();
}

function liveRow(i, k, title, role, color, tag, shortTitle) {
  const a = AG[i], row = rows[i];
  a.k = k; a.full = liveClip(title, 72); a.zh = shortTitle ? liveClip(shortTitle, 20) : liveClip(title, 46);
  a.role = role; a.tag = tag || role.split(' · ')[0]; a.col = color;
  AGC[i] = hex3(color);
  if (!row) return;
  row.el.style.setProperty('--c', color);
  const kk = row.el.querySelector('.k'); if (kk) kk.textContent = k;
  const zz = row.el.querySelector('.z'); if (zz) zz.textContent = `${a.full} · ${a.role}`;
}

function liveClearAgents() {
  for (let i = 0; i < AG.length; i++) {
    const a = AG[i];
    a.inbox = []; a.cur = null; a.prog = 0; a.dur = 1; a.outs = 0; a.tok = 0;
    a.act = 0; a.flash = 0; a.bad = 0; a.hitT = 0; a.cur = null;
    liveRow(i, `N${i}`, 'SYNC', 'Connecting to T3', '#6b7685', 'SYNC');
  }
}

function liveApply(snapshot) {
  liveData = snapshot;
  const projects = (snapshot.projects || []).slice(0, 3);
  const threads = (snapshot.threads || []).slice().sort((a, b) =>
    liveRank(a) - liveRank(b) || (Date.parse(b.updatedAt) || 0) - (Date.parse(a.updatedAt) || 0));
  const totals = snapshot.totals || {};
  const projectName = id => (snapshot.projects || []).find(p => p.id === id)?.title || 'T3';

  tasks.length = 0;
  signals.length = 0;
  feed.length = 0;
  tape.length = 0;
  liveSlots = new Map();
  liveProjects = new Map();
  liveThreads = new Map();
  liveRunning = totals.running || threads.filter(t => t.status === 'running').length;
  liveWaiting = totals.waiting || threads.filter(t => t.status === 'waiting').length;
  liveNeeds = totals.needsInput || 0;
  liveDone = threads.filter(t => t.status === 'completed').length;
  const liveFailed = threads.filter(t => t.status === 'failed').length;
  const chRows = [
    ['RUNNING', totals.running || 0, '#3ce69a'],
    ['WAITING', totals.waiting || 0, '#ffb547'],
    ['DONE', liveDone, '#45e6f5'],
    ['FAILED', liveFailed, '#ff4d5e'],
    ['PROJECTS', projects.length, '#a774ff'],
    ['THREADS', totals.threads || 0, '#3b7cff']
  ];
  chRows.forEach(([label, count, color], j) => { CH[j].en = label; CH[j].zh = ''; CH[j].col = color; chanN[j] = count; chanFlash[j] = 0; });

  liveClearAgents();

  // Slot 0 is the real T3 core; slots 1..3 are projects; slots 4..12 are threads.
  const envLabel = snapshot.environments?.[0]?.label || 'T3';
  liveRow(0, 'T3', envLabel, `${totals.running || 0} running · ${totals.threads || 0} threads · ${totals.environments || 0} env`, '#a6f1ff', 'CORE');
  Object.assign(AG[0], {cur: null, inbox: [], prog: 0, outs: totals.threads || 0});

  let slot = 1;
  for (const project of projects) {
    const color = liveProjectColor(project.id);
    liveProjects.set(project.id, slot);
    liveRow(slot, `P${slot}`, project.title || 'Project',
      `${project.activeCount || 0} active · ${project.threadCount || 0} threads`, color, 'PROJECT');
    Object.assign(AG[slot], project.activeCount > 0
      ? {cur: {id: `P${slot}`, name: `${project.activeCount} active`, rework: 0}, prog: clamp(project.activeCount / Math.max(1, project.threadCount || 1), .08, 1), dur: 1, inbox: [], outs: project.activeCount}
      : {cur: null, inbox: [], prog: 0, outs: 0});
    slot++;
  }

  const maxThreads = 13 - slot;
  for (const thread of threads.slice(0, maxThreads)) {
    const st = liveStatus(thread);
    const status = st.label;
    const color = st.color;
    const project = projectName(thread.projectId);
    liveSlots.set(thread.threadId, slot);
    liveThreads.set(slot, thread);
    liveRow(slot, `T${slot - projects.length}`, thread.title || 'Untitled thread',
      `${status} · ${project}`, color, status, liveClip(thread.title, 18));
    Object.assign(AG[slot], {
      cur: {id: String(thread.threadId || '').slice(0, 6), name: thread.title || 'Thread', rework: 0},
      prog: st.prog,
      dur: 1,
      inbox: [],
      outs: thread.status === 'running' ? 1 : 0
    });
    slot++;
  }

  // The crawler row becomes the live "needs you" counter; the probe itself stays as a visual.
  liveRow(13, 'NEED', 'NEEDS YOU', `${liveNeeds} pending · ${liveWaiting} waiting`, '#ffb547', 'WATCH');
  Object.assign(AG[13], {cur: null, inbox: [], prog: 0, outs: liveNeeds});

  const recent = threads.slice().sort((a, b) => (Date.parse(b.updatedAt) || 0) - (Date.parse(a.updatedAt) || 0));
  for (const thread of recent.slice(0, 12)) {
    const inRing = liveSlots.has(thread.threadId);
    const a = inRing ? liveSlots.get(thread.threadId) : 0;
    const st = liveStatus(thread);
    const text = liveClip(thread.title, 64);
    feed.push({
      t: hms(new Date(thread.updatedAt || Date.now())),
      a,
      k: inRing ? AG[a].k : String(thread.threadId || '').slice(0, 4).toUpperCase(),
      col: inRing ? AG[a].col : st.color,
      verb: st.label,
      text,
      kind: st.label === 'FAILED' ? 'bad' : st.label === 'DONE' ? 'ship' : ''
    });
  }
  const mapped = recent.find(thread => liveSlots.has(thread.threadId));
  const latest = mapped
    ? feed.find(entry => entry.a === liveSlots.get(mapped.threadId))
    : feed[0];
  const cap = latest || {a: 0, verb: 'LIVE', text: 'No T3 threads yet', kind: ''};
  caption = {a: cap.a, verb: cap.verb, text: cap.text, kind: cap.kind || ''};
  for (const entry of feed.slice(0, 8)) tape.push(`${entry.k || AG[entry.a].k} ${entry.verb} ${entry.text}`);

  lastDispatch = threads[0] ? String(threads[0].threadId).slice(0, 6) : 'T3';
  lastHand = null;
  bunHot.fill(0);
  total = liveDone;
  passN = liveDone;
  failN = threads.filter(t => t.status === 'failed').length;
  tokDay = totals.threads || 0;
  livePulseAcc = 1.3;
  $('#ltMeta').textContent = `${projects.length} projects · ${totals.threads || 0} threads`;
  needsT = 1.2;
  drawRing();
  drawTape();
  renderList();
  renderFeed();
  renderCap();
  renderBottom();
}

/* Replace the simulated bottom strip with real T3 numbers. */
renderBottom = function () {
  if (!liveData) {
    for (const id of ['#bTopo', '#bRate', '#bOut', '#bPass', '#bTok']) $(id).textContent = '—';
    $('#mOut').textContent = '0'; $('#mLive').textContent = '0'; $('#mTok').textContent = '0';
    $('#feedMeta').textContent = 'SYNCING';
    return;
  }
  const t = liveData.totals || {};
  $('#bTopo').innerHTML = `${fmt(t.projects || 0)}<small>projects</small>`;
  $('#bTopoS').innerHTML = `<b>${fmt(t.threads || 0)}</b> threads · <b>${fmt(t.environments || 0)}</b> env`;
  $('#bRate').innerHTML = `${fmt(t.running || 0)}<small>active</small>`;
  $('#bRateS').innerHTML = `${fmt(t.needsInput || 0)} need you · ${fmt(t.openPRs || 0)} open PRs`;
  $('#bOut').textContent = fmt(liveDone);
  $('#bOutS').innerHTML = `<b>${fmt(t.threads || 0)}</b> threads · <b>${fmt(t.running || 0)}</b> running`;
  $('#bOutBar').style.width = `${t.threads ? Math.min(100, liveDone / t.threads * 100) : 0}%`;
  $('#bPass').textContent = fmt(t.needsInput || 0);
  $('#bPassS').innerHTML = `<b>${fmt(liveWaiting)}</b> waiting · <b>${fmt(liveNeeds)}</b> approvals`;
  $('#bTok').textContent = fmt(t.threads || 0);
  $('#bTokS').innerHTML = `<b>${fmt(t.projects || 0)}</b> projects · <b>${fmt(t.environments || 0)}</b> env`;
  $('#bFps').innerHTML = glOK ? `${fps}<small>fps</small>` : '—';
  $('#bFpsS').innerHTML = glOK ? `${MODES[modeI].zh} · DPR <b>${pr.toFixed(2)}</b>` : 'WEBGL OFF';
  $('#feedMeta').textContent = `${fmt(t.threads || 0)} threads · ${fmt(t.running || 0)} running`;
  $('#mOut').textContent = fmt(liveDone);
  $('#mLive').textContent = fmt(t.running || 0);
  $('#mTok').textContent = fmt(t.threads || 0);
};

/* Real pulses: a running thread receives a signal from its project cluster. */
simStep = function (dt) {
  simT += dt;
  partStep(dt);
  for (let i = signals.length - 1; i >= 0; i--) {
    const s = signals[i];
    s.u += dt / s.dur;
    if (s.bun >= 0) bunHot[s.bun] = 1;
    if (s.mid && !s.midDone && s.u >= s.mid) { s.midDone = true; s.onMid(); }
    if (s.u >= 1 && !s.done) {
      s.done = true;
      if (s.to >= 0) AG[s.to].flash = 1;
      if (s.cb) s.cb();
    }
    if (s.u >= 1 + s.tr * s.gap) signals.splice(i, 1);
  }
  livePulseAcc += dt;
  if (livePulseAcc >= 1.25) {
    livePulseAcc = 0;
    for (const [slot, thread] of liveThreads) {
      if (thread.status !== 'running') continue;
      const from = liveProjects.get(thread.projectId) || 0;
      if (from !== slot) sendSignal(from, slot, liveStatus(thread).color, null, 'live');
    }
  }
};

/* Initial state: stop the opening simulation and show a neutral sync state. */
liveClearAgents();
tasks.length = 0;
signals.length = 0;
feed.length = 0;
tape.length = 0;
caption = {a: 0, verb: 'SYNCING', text: 'Connecting to T3', kind: ''};
for (let i = 0; i < AG.length; i++) AG[i].cur = null;
$('#ltMeta').textContent = 'connecting to T3';
renderList(); renderFeed(); renderCap(); renderBottom(); drawRing(); drawTape();

/* Fetch now and every 6s while the theme is visible. */
async function liveLoad() {
  try {
    liveApply(await liveFetchSnapshot());
  } catch (e) {
    caption = {a: 0, verb: 'NO SIGNAL', text: e.message || 'T3 API unavailable', kind: 'bad'};
    capDirty = true;
    renderCap();
  }
}
host.__nr.debug = {
  get zoom() { return cam ? cam.zoom : null; },
  get channels() { return CH.map((c, j) => `${c.en} · ${chanN[j]}`); },
  get agents() { return AG.map(a => `${a.k} ${a.zh} · ${a.role}`); }
};
liveLoad();
setInterval(() => { if (!host.hidden) liveLoad(); }, 6000);
