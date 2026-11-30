import os from 'node:os';
import { readFile, statfs } from 'node:fs/promises';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);

const PROC_STAT = '/proc/stat';
const PROC_MEMINFO = '/proc/meminfo';
const PROC_NETDEV = '/proc/net/dev';
const SERVICE_UNITS = ['t3code.service', 'agent-display.service', 'agent-display-tunnel.service'];
const SERVICE_CACHE_MS = 10_000;
const PROCESS_CACHE_MS = 2_500;

let processCache = { at: 0, value: [] };
let serviceCache = { at: 0, value: [] };

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

export function parseProcStat(text) {
  const cpu = { total: 0, idle: 0 };
  const cores = [];
  for (const line of String(text).split(/\r?\n/)) {
    const match = line.match(/^cpu(\d*)\s+(.*)$/);
    if (!match) continue;
    const values = match[2].trim().split(/\s+/).map(Number);
    if (values.length < 4 || values.some(value => !Number.isFinite(value))) continue;
    const total = values.slice(0, 8).reduce((sum, value) => sum + value, 0);
    // guest/guest_nice are already included in user/nice; stop at steal.
    const idle = values[3] + (values[4] || 0);
    if (match[1] === '') {
      cpu.total = total;
      cpu.idle = idle;
    } else {
      cores.push({ id: Number(match[1]), total, idle });
    }
  }
  cores.sort((a, b) => a.id - b.id);
  return { cpu, cores };
}

function parseMeminfoBytes(text) {
  const values = {};
  for (const line of String(text).split(/\r?\n/)) {
    const match = line.match(/^([A-Za-z0-9_()]+):\s+(\d+)(?:\s+kB)?/);
    if (!match) continue;
    values[match[1]] = Number(match[2]) * 1024;
  }
  return values;
}

export function parseMeminfo(text) {
  const values = parseMeminfoBytes(text);
  const total = values.MemTotal || 0;
  const available = Number.isFinite(values.MemAvailable) ? values.MemAvailable : values.MemFree || 0;
  const swapTotal = values.SwapTotal || 0;
  const swapFree = values.SwapFree || 0;
  return {
    totalBytes: total,
    usedBytes: Math.max(0, total - available),
    availableBytes: available,
    freeBytes: values.MemFree || 0,
    buffersBytes: values.Buffers || 0,
    cachedBytes: (values.Cached || 0) + (values.SReclaimable || 0),
    swapTotalBytes: swapTotal,
    swapUsedBytes: Math.max(0, swapTotal - swapFree)
  };
}

export function parseNetDev(text) {
  let rxBytes = 0;
  let txBytes = 0;
  for (const line of String(text).split(/\r?\n/)) {
    const match = line.match(/^\s*([^:]+):\s*(.*)$/);
    if (!match) continue;
    const name = match[1].trim();
    if (name === 'lo') continue;
    const fields = match[2].trim().split(/\s+/).map(Number);
    if (fields.length < 16 || fields.some(value => !Number.isFinite(value))) continue;
    rxBytes += fields[0];
    txBytes += fields[8];
  }
  return { rxBytes, txBytes };
}

export function parsePs(text) {
  const rows = [];
  for (const line of String(text).split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const parts = trimmed.split(/\s+/);
    if (parts.length < 5) continue;
    const pid = Number(parts[0]);
    const cpu = Number(parts[1]);
    const mem = Number(parts[2]);
    const rss = Number(parts[3]);
    if (![pid, cpu, mem, rss].every(Number.isFinite)) continue;
    rows.push({
      pid,
      cpu,
      mem,
      rssBytes: rss * 1024,
      name: parts.slice(4).join(' ')
    });
  }
  return rows;
}

function usage(previous, current) {
  if (!previous || !current) return null;
  const total = current.total - previous.total;
  const idle = current.idle - previous.idle;
  if (total <= 0) return null;
  return clamp(100 * (1 - idle / total), 0, 100);
}

async function readText(file) {
  try { return await readFile(file, 'utf8'); } catch { return ''; }
}

async function readProcesses() {
  if (processCache.value.length && Date.now() - processCache.at < PROCESS_CACHE_MS) {
    return processCache.value;
  }
  try {
    const { stdout } = await execFileAsync('ps', ['-eo', 'pid=,%cpu=,%mem=,rss=,comm=', '--sort=-%cpu'], {
      timeout: 3000,
      maxBuffer: 1024 * 1024
    });
    processCache = { at: Date.now(), value: parsePs(stdout) };
  } catch {
    processCache = { at: Date.now(), value: [] };
  }
  return processCache.value;
}

async function readServices() {
  if (serviceCache.value.length && Date.now() - serviceCache.at < SERVICE_CACHE_MS) {
    return serviceCache.value;
  }
  let lines = [];
  try {
    const { stdout } = await execFileAsync('systemctl', ['--user', 'is-active', ...SERVICE_UNITS], {
      timeout: 2500,
      maxBuffer: 64 * 1024
    });
    lines = stdout.trim().split(/\r?\n/);
  } catch (error) {
    lines = String(error.stdout || '').trim().split(/\r?\n/);
  }
  const value = SERVICE_UNITS.map((name, index) => ({
    name,
    active: (lines[index] || 'unknown').trim() || 'unknown'
  }));
  serviceCache = { at: Date.now(), value };
  return value;
}

async function readDisk() {
  try {
    const stats = await statfs('/');
    const totalBytes = Number(stats.blocks) * Number(stats.bsize);
    const freeBytes = Number(stats.bfree) * Number(stats.bsize);
    const availableBytes = Number(stats.bavail) * Number(stats.bsize);
    return {
      path: '/',
      totalBytes,
      usedBytes: Math.max(0, totalBytes - freeBytes),
      availableBytes,
      usage: totalBytes > 0 ? clamp(100 * (1 - freeBytes / totalBytes), 0, 100) : null
    };
  } catch {
    return { path: '/', totalBytes: 0, usedBytes: 0, availableBytes: 0, usage: null };
  }
}

export async function getSystemSnapshot({ previous = null, lastSnapshotAt = null } = {}) {
  const [statText, memText, netText, disk, processes, services] = await Promise.all([
    readText(PROC_STAT),
    readText(PROC_MEMINFO),
    readText(PROC_NETDEV),
    readDisk(),
    readProcesses(),
    readServices()
  ]);

  const stat = parseProcStat(statText);
  const memory = parseMeminfo(memText);
  const network = parseNetDev(netText);
  const now = Date.now();
  const cpuUsage = usage(previous?.cpu, stat.cpu);
  const perCore = stat.cores.map((core, index) => usage(previous?.cores?.[index], core));
  const elapsed = previous ? Math.max(0.001, (now - previous.at) / 1000) : 0;
  const rxRate = previous && elapsed ? Math.max(0, (network.rxBytes - previous.network.rxBytes) / elapsed) : null;
  const txRate = previous && elapsed ? Math.max(0, (network.txBytes - previous.network.txBytes) / elapsed) : null;

  const rows = [...processes].sort((a, b) => b.cpu - a.cpu);
  const byMemory = [...processes].sort((a, b) => b.rssBytes - a.rssBytes);
  const cpus = os.cpus();
  const totalMemory = memory.totalBytes || os.totalmem();
  const boardMemory = process.memoryUsage();

  const snapshot = {
    generatedAt: new Date(now).toISOString(),
    host: {
      hostname: os.hostname(),
      platform: os.platform(),
      arch: os.arch(),
      release: os.release(),
      uptimeSeconds: Math.round(os.uptime())
    },
    cpu: {
      usage: cpuUsage,
      perCore,
      cores: cpus.length,
      model: cpus[0]?.model || 'unknown',
      speedMHz: cpus[0]?.speed || null,
      load1: os.loadavg()[0],
      load5: os.loadavg()[1],
      load15: os.loadavg()[2]
    },
    memory: {
      ...memory,
      totalBytes: totalMemory,
      usage: totalMemory > 0 ? clamp(100 * memory.usedBytes / totalMemory, 0, 100) : null
    },
    disk,
    network: {
      rxBytes: network.rxBytes,
      txBytes: network.txBytes,
      rxRate,
      txRate
    },
    processes: rows.slice(0, 8),
    processesByMemory: byMemory.slice(0, 8),
    processCount: processes.length,
    services,
    board: {
      pid: process.pid,
      node: process.version,
      uptimeSeconds: Math.round(process.uptime()),
      rssBytes: boardMemory.rss,
      heapUsedBytes: boardMemory.heapUsed,
      lastSnapshotAt
    }
  };

  return {
    snapshot,
    previous: {
      at: now,
      cpu: stat.cpu,
      cores: stat.cores,
      network
    }
  };
}
