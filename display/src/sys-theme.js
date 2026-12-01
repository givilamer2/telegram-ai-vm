/* ===== SYS · VM resource monitor =====
   Reads /api/system from the display server. The server samples /proc,
   statfs, ps and systemctl; this theme only renders. */
function mountSys(host, SR) {
  'use strict';

  const $ = (id) => SR.getElementById(id);
  const board = $('sBoard');
  const TOKEN_KEY = 't3live.token';
  const POLL_MS = 3000;
  const HISTORY = 60;

  let token = '';
  let data = null;
  let history = [];
  let timer = null;
  let clockTimer = null;
  let loading = false;
  let loadSeq = 0;
  let warmed = false;

  function readToken() {
    try {
      const match = location.pathname.match(/^\/d\/([^/]+)/);
      if (match) return decodeURIComponent(match[1]);
    } catch { /* file:// */ }
    try {
      const query = new URLSearchParams(location.search).get('token');
      if (query) return query;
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

  function clamp(value, min, max) {
    return Math.min(max, Math.max(min, value));
  }

  function round(value) {
    return Number.isFinite(value) ? Math.round(value) : null;
  }

  function cpuLabel(d) {
    return d.cpu.model && d.cpu.model !== 'unknown' ? d.cpu.model : d.host.arch;
  }

  const TONE = { green: '#38f2a0', amber: '#ffc55c', red: '#ff6675', mute: '#7c9ca0' };

  function tone(percent) {
    if (!Number.isFinite(percent)) return TONE.mute;
    if (percent >= 85) return TONE.red;
    if (percent >= 65) return TONE.amber;
    return TONE.green;
  }

  function fmtBytes(bytes, digits = 1) {
    const value = Number(bytes);
    if (!Number.isFinite(value) || value < 0) return '--';
    if (value >= 1024 ** 4) return (value / 1024 ** 4).toFixed(digits) + ' TiB';
    if (value >= 1024 ** 3) return (value / 1024 ** 3).toFixed(digits) + ' GiB';
    if (value >= 1024 ** 2) return (value / 1024 ** 2).toFixed(digits) + ' MiB';
    if (value >= 1024) return (value / 1024).toFixed(digits) + ' KiB';
    return Math.round(value) + ' B';
  }

  function fmtRate(bytesPerSecond) {
    if (!Number.isFinite(bytesPerSecond)) return '--';
    return fmtBytes(bytesPerSecond, 1) + '/s';
  }

  function duration(seconds) {
    const value = Math.max(0, Math.round(Number(seconds) || 0));
    const days = Math.floor(value / 86400);
    const hours = Math.floor((value % 86400) / 3600);
    const minutes = Math.floor((value % 3600) / 60);
    if (days > 0) return days + 'd ' + hours + 'h';
    if (hours > 0) return hours + 'h ' + minutes + 'm';
    return minutes + 'm ' + (value % 60) + 's';
  }

  function ago(iso) {
    const time = Date.parse(iso);
    if (!Number.isFinite(time)) return 'not yet';
    const seconds = Math.max(0, Math.round((Date.now() - time) / 1000));
    if (seconds < 5) return 'now';
    if (seconds < 60) return seconds + 's ago';
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return minutes + 'm ago';
    return Math.floor(minutes / 60) + 'h ago';
  }

  function clockTime(iso) {
    const date = iso ? new Date(iso) : new Date();
    if (Number.isNaN(date.getTime())) return '--:--:--';
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
  }

  function setLink(text, mode) {
    $('sLink').className = 'link' + (mode ? ' ' + mode : '');
    $('sLinkText').textContent = text;
  }

  function setBanner(text, mode) {
    const banner = $('sBanner');
    if (!text) { banner.hidden = true; return; }
    banner.hidden = false;
    banner.className = 'banner ' + (mode || 'err');
    banner.textContent = text;
  }

  function setBar(node, percent) {
    const value = Number.isFinite(percent) ? clamp(percent, 0, 100) : 0;
    node.style.width = value.toFixed(1) + '%';
    node.style.background = tone(percent);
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
        const error = new Error(detail || ('HTTP ' + response.status));
        error.code = response.status;
        throw error;
      }
      return await response.json();
    } catch (error) {
      if (error && error.name === 'AbortError') {
        const timeoutError = new Error('VM metrics did not answer in time');
        timeoutError.code = 0;
        throw timeoutError;
      }
      throw error;
    } finally {
      clearTimeout(timeout);
    }
  }

  function renderMetrics(d) {
    const cpuPercent = d.cpu.usage;
    const memoryPercent = d.memory.usage;
    const diskPercent = d.disk.usage;
    const loadPercent = d.cpu.cores ? (d.cpu.load1 / d.cpu.cores) * 100 : null;
    const tiles = [
      ['CPU', cpuPercent === null ? '--' : Math.round(cpuPercent) + '%', (d.cpu.cores || 0) + ' cores · ' + cpuLabel(d), tone(cpuPercent)],
      ['MEMORY', memoryPercent === null ? '--' : Math.round(memoryPercent) + '%', fmtBytes(d.memory.usedBytes, 1) + ' / ' + fmtBytes(d.memory.totalBytes, 1), tone(memoryPercent)],
      ['DISK /', diskPercent === null ? '--' : Math.round(diskPercent) + '%', fmtBytes(d.disk.usedBytes, 1) + ' / ' + fmtBytes(d.disk.totalBytes, 1), tone(diskPercent)],
      ['LOAD 1m', d.cpu.load1.toFixed(2), '5m ' + d.cpu.load5.toFixed(2) + ' · 15m ' + d.cpu.load15.toFixed(2), tone(loadPercent)]
    ];

    const hostEl = $('sMetrics');
    hostEl.replaceChildren();
    for (const [label, value, sub, color] of tiles) {
      const card = el('div', 'metric');
      card.style.setProperty('--tone', color);
      card.append(el('div', 'label', label));
      card.append(el('div', 'value', value));
      card.append(el('div', 'sub', sub));
      card.append(el('div', 'bar'));
      hostEl.append(card);
    }
  }

  function pathFor(values, width, height, padTop, padBottom, normalizeMax) {
    if (!values.length) return { line: '', area: '' };
    const max = normalizeMax || Math.max(1, ...values);
    const usable = Math.max(1, width);
    const inner = Math.max(1, height - padTop - padBottom);
    const list = values.length === 1 ? [values[0], values[0]] : values;
    const points = list.map((value, index) => {
      const x = (index / Math.max(1, list.length - 1)) * usable;
      const ratio = clamp(value / max, 0, 1);
      const y = height - padBottom - ratio * inner;
      return [x, y];
    });
    const line = points.map(([x, y], index) => (index === 0 ? 'M' : 'L') + x.toFixed(1) + ' ' + y.toFixed(1)).join(' ');
    const first = points[0];
    const last = points[points.length - 1];
    const area = line + ' L ' + last[0].toFixed(1) + ' ' + (height - padBottom) + ' L ' + first[0].toFixed(1) + ' ' + (height - padBottom) + ' Z';
    return { line, area };
  }

  function renderCpu(d) {
    const values = history.map(sample => sample.cpu).filter(value => Number.isFinite(value));
    const chart = pathFor(values, 600, 180, 10, 10, 100);
    $('sCpuLine').setAttribute('d', chart.line);
    $('sCpuArea').setAttribute('d', chart.area);
    const cpuColor = tone(d.cpu.usage);
    $('sCpuLine').setAttribute('stroke', cpuColor);
    const fillStop = SR.querySelector('#sCpuFill stop');
    if (fillStop) fillStop.setAttribute('stop-color', cpuColor);
    $('sCpuNow').textContent = d.cpu.usage === null ? '--%' : Math.round(d.cpu.usage) + '%';
    $('sCpuNow').style.color = cpuColor;
    $('sCpuModel').textContent = cpuLabel(d) + ' · ' + d.cpu.cores + ' cores';
    $('sLoad').textContent = 'LOAD ' + d.cpu.load1.toFixed(2) + ' · 5m ' + d.cpu.load5.toFixed(2) + ' · 15m ' + d.cpu.load15.toFixed(2);
    $('sProcCount').textContent = (d.processCount || 0) + ' PROCESSES';

    const hostEl = $('sCores');
    const cores = Array.isArray(d.cpu.perCore) ? d.cpu.perCore : [];
    if (hostEl.children.length !== cores.length) {
      hostEl.replaceChildren();
      cores.forEach((_, index) => {
        const row = el('div', 'core');
        row.append(el('span', 'ct', 'C' + index));
        const bar = el('span', 'cbar');
        bar.append(el('i'));
        row.append(bar);
        row.append(el('b', '', '--'));
        hostEl.append(row);
      });
    }
    cores.forEach((percent, index) => {
      const row = hostEl.children[index];
      if (!row) return;
      const bar = row.querySelector('.cbar i');
      const label = row.querySelector('b');
      const value = Number.isFinite(percent) ? clamp(percent, 0, 100) : 0;
      bar.style.width = value.toFixed(1) + '%';
      bar.style.background = tone(percent);
      label.textContent = Number.isFinite(percent) ? Math.round(percent) + '%' : '--';
    });
  }

  function renderKv(container, rows) {
    container.replaceChildren();
    for (const [label, value, warn] of rows) {
      const row = el('div');
      row.append(el('span', '', label));
      row.append(el('b', warn ? 'warnv' : '', value));
      container.append(row);
    }
  }

  function renderMemory(d) {
    const memory = d.memory;
    const percent = memory.usage;
    $('sMemPct').textContent = percent === null ? '--%' : Math.round(percent) + '%';
    const big = $('sMemBig');
    big.replaceChildren(document.createTextNode(fmtBytes(memory.usedBytes, 2)), el('small', '', '/ ' + fmtBytes(memory.totalBytes, 2)));
    big.style.color = tone(percent);
    setBar($('sMemBar'), percent);
    renderKv($('sMemKv'), [
      ['AVAILABLE', fmtBytes(memory.availableBytes, 1)],
      ['CACHED', fmtBytes(memory.cachedBytes, 1)],
      ['SWAP', memory.swapTotalBytes ? fmtBytes(memory.swapUsedBytes, 1) + ' / ' + fmtBytes(memory.swapTotalBytes, 1) : 'none']
    ]);
  }

  function renderDisk(d) {
    const disk = d.disk;
    const percent = disk.usage;
    $('sDiskPct').textContent = percent === null ? '--%' : Math.round(percent) + '%';
    const big = $('sDiskBig');
    big.replaceChildren(document.createTextNode(fmtBytes(disk.usedBytes, 2)), el('small', '', '/ ' + fmtBytes(disk.totalBytes, 2)));
    big.style.color = tone(percent);
    setBar($('sDiskBar'), percent);
    renderKv($('sDiskKv'), [
      ['MOUNT', disk.path || '/'],
      ['AVAILABLE', fmtBytes(disk.availableBytes, 1)],
      ['USED', fmtBytes(disk.usedBytes, 1)]
    ]);
  }

  function renderNetwork(d) {
    const network = d.network;
    $('sRxRate').textContent = fmtRate(network.rxRate);
    $('sTxRate').textContent = fmtRate(network.txRate);
    $('sRxTotal').textContent = fmtBytes(network.rxBytes, 1);
    $('sTxTotal').textContent = fmtBytes(network.txBytes, 1);
    $('sNetTotal').textContent = 'Σ ' + fmtBytes((network.rxBytes || 0) + (network.txBytes || 0), 1);

    const rxValues = history.map(sample => sample.rx);
    const txValues = history.map(sample => sample.tx);
    const max = Math.max(1, ...rxValues, ...txValues);
    const rx = pathFor(rxValues, 300, 60, 3, 3, max);
    const tx = pathFor(txValues, 300, 60, 3, 3, max);
    $('sNetRxPath').setAttribute('d', rx.line);
    $('sNetTxPath').setAttribute('d', tx.line);
  }

  function procTable(container, rows) {
    container.replaceChildren();
    const head = el('div', 'proc-row head');
    head.append(el('span', 'pid', 'PID'));
    head.append(el('span', 'pname', 'PROCESS'));
    head.append(el('span', 'num', 'CPU'));
    head.append(el('span', 'num', 'MEM'));
    head.append(el('span', 'num rss', 'RSS'));
    container.append(head);

    if (!rows.length) {
      container.append(el('div', 'proc-empty', 'NO PROCESS DATA'));
      return;
    }
    for (const row of rows) {
      const line = el('div', 'proc-row');
      line.append(el('span', 'pid', row.pid));
      line.append(el('span', 'pname', row.name || '?'));
      const cpu = el('span', 'num' + (row.cpu >= 85 ? ' crit' : row.cpu >= 50 ? ' hot' : ''), Number(row.cpu).toFixed(1));
      const mem = el('span', 'num', Number(row.mem).toFixed(1));
      line.append(cpu, mem);
      line.append(el('span', 'num rss', fmtBytes(row.rssBytes, 0)));
      container.append(line);
    }
  }

  function renderSystem(d) {
    const cells = [
      ['HOST', d.host.hostname],
      ['KERNEL', d.host.release],
      ['PLATFORM', d.host.platform + ' · ' + d.host.arch],
      ['CPU', d.cpu.cores + ' × ' + cpuLabel(d)],
      ['UPTIME', duration(d.host.uptimeSeconds)],
      ['T3 SNAPSHOT', ago(d.board.lastSnapshotAt)],
      ['BOARD UPTIME', duration(d.board.uptimeSeconds)],
      ['BOARD RSS', fmtBytes(d.board.rssBytes, 1)]
    ];
    const grid = $('sSysGrid');
    grid.replaceChildren();
    for (const [label, value] of cells) {
      const cell = el('div', 'sys-cell');
      cell.append(el('small', '', label));
      cell.append(el('b', '', value));
      grid.append(cell);
    }

    const services = $('sServiceList');
    services.replaceChildren();
    let active = 0;
    for (const service of d.services || []) {
      if (service.active === 'active') active += 1;
      const chip = el('span', 'service ' + (service.active === 'active' ? 'ok' : 'bad'));
      chip.append(el('span', 'dot'));
      chip.append(document.createTextNode(service.name.replace(/\.service$/, '') + ' · ' + service.active));
      services.append(chip);
    }
    $('sServiceCount').textContent = active + '/' + (d.services || []).length;
    $('sServices').textContent = active + '/' + (d.services || []).length + ' SERVICES';
  }

  function renderStatus(d) {
    $('sHost').textContent = 'HOST ' + String(d.host.hostname || '--').toUpperCase();
    $('sKernel').textContent = 'KERNEL ' + String(d.host.release || '--');
    $('sSample').textContent = 'SYNC ' + clockTime(d.generatedAt);
  }

  function render() {
    if (!data) return;
    $('sPair').hidden = true;
    setBanner('');
    board.classList.remove('stale');
    $('sStale').hidden = true;
    renderMetrics(data);
    renderCpu(data);
    renderMemory(data);
    renderDisk(data);
    renderNetwork(data);
    procTable($('sTopCpu'), data.processes || []);
    procTable($('sTopMem'), data.processesByMemory || []);
    renderSystem(data);
    renderStatus(data);
    setLink('LINK ACTIVE', 'ok');
  }

  function renderPairing() {
    $('sPair').hidden = false;
    setBanner('PAIRING REQUIRED — open the board from the bot menu or paste the token above.', 'warn');
    $('sMetrics').replaceChildren();
    $('sCpuNow').textContent = '--%';
    $('sCpuModel').textContent = '';
    $('sMemPct').textContent = '--%';
    $('sDiskPct').textContent = '--%';
    $('sMemBig').textContent = '--';
    $('sDiskBig').textContent = '--';
    $('sCores').replaceChildren();
    $('sTopCpu').replaceChildren(el('div', 'proc-empty', 'PAIRING REQUIRED'));
    $('sTopMem').replaceChildren(el('div', 'proc-empty', 'PAIRING REQUIRED'));
    $('sSysGrid').replaceChildren();
    $('sServiceList').replaceChildren();
    setLink('PAIRING REQUIRED', 'warn');
    $('sStale').hidden = true;
    board.classList.remove('stale');
  }

  function renderNoSignal(error) {
    $('sPair').hidden = true;
    setBanner((error && error.message ? error.message : 'VM metrics did not answer') + ' — retrying automatically.', 'err');
    $('sMetrics').replaceChildren();
    $('sCores').replaceChildren();
    $('sTopCpu').replaceChildren(el('div', 'proc-empty', 'NO SIGNAL'));
    $('sTopMem').replaceChildren(el('div', 'proc-empty', 'NO SIGNAL'));
    $('sSysGrid').replaceChildren();
    $('sServiceList').replaceChildren();
    setLink('NO SIGNAL', 'err');
    $('sStale').hidden = true;
    board.classList.remove('stale');
  }

  function renderStale(error) {
    board.classList.add('stale');
    $('sStale').hidden = false;
    setBanner('LINK LOST — showing the last sample. ' + (error && error.message ? error.message : ''), 'warn');
    setLink('LINK LOST', 'err');
  }

  async function load(manual) {
    if (loading) return;
    loading = true;
    const seq = ++loadSeq;
    setLink('SYNCING', '');
    if (manual) $('sRefresh').classList.add('spin');
    try {
      const snapshot = await api('/api/system');
      if (seq !== loadSeq) return;
      data = snapshot;
      const cpu = data.cpu.usage;
      if (Number.isFinite(cpu)) {
        history.push({
          cpu,
          mem: Number.isFinite(data.memory.usage) ? data.memory.usage : 0,
          rx: Number.isFinite(data.network.rxRate) ? data.network.rxRate : 0,
          tx: Number.isFinite(data.network.txRate) ? data.network.txRate : 0
        });
        if (history.length > HISTORY) history.shift();
      }
      render();
      if (!warmed && !Number.isFinite(data.cpu.usage)) {
        warmed = true;
        setTimeout(() => { if (!document.hidden && !host.hidden) load(false); }, 700);
      }
    } catch (error) {
      if (seq !== loadSeq) return;
      if (error.code === 401) renderPairing();
      else if (!data) renderNoSignal(error);
      else renderStale(error);
    } finally {
      if (seq === loadSeq) loading = false;
      if (manual) $('sRefresh').classList.remove('spin');
    }
  }

  function tickClock() {
    if (host.hidden) return;
    const now = new Date();
    $('sClock').textContent = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' });
    $('sDate').textContent = now.toLocaleDateString([], { month: '2-digit', day: '2-digit' }).replace('/', '.');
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

    $('sRefresh').addEventListener('click', () => load(true));
    $('sPairForm').addEventListener('submit', (event) => {
      event.preventDefault();
      const value = $('sPairInput').value.trim();
      if (!value) return;
      token = value;
      try { localStorage.setItem(TOKEN_KEY, value); } catch { /* ignore */ }
      $('sPair').hidden = true;
      load(true);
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
