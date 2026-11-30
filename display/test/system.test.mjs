import test from 'node:test';
import assert from 'node:assert/strict';
import { getSystemSnapshot, parseMeminfo, parseNetDev, parseProcStat, parsePs } from '../lib/system.mjs';

const STAT = `cpu  100 0 50 1000 20 0 0 0 0 0
cpu0 50 0 25 500 10 0 0 0 0 0
cpu1 50 0 25 500 10 0 0 0 0 0
intr 1 2 3
`;

const MEMINFO = `MemTotal:       1000 kB
MemFree:         100 kB
MemAvailable:    400 kB
Buffers:          50 kB
Cached:          200 kB
SReclaimable:     25 kB
SwapTotal:       500 kB
SwapFree:        300 kB
`;

const NETDEV = `Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 999 1 0 0 0 0 0 0 999 1 0 0 0 0 0 0
  eth0: 1000 10 0 0 0 0 0 0 2000 20 0 0 0 0 0 0
`;

const PS = `    1  0.0  0.1  1234 node
   42 12.5  2.3  5678 chrome-headless
`;

test('parseProcStat reads total, idle, and per-core counters', () => {
  const stat = parseProcStat(STAT);
  assert.equal(stat.cpu.total, 1170);
  assert.equal(stat.cpu.idle, 1020);
  assert.equal(stat.cores.length, 2);
  assert.equal(stat.cores[0].id, 0);
  assert.equal(stat.cores[1].total, 585);
});

test('parseMeminfo converts kB to bytes and derives used/swap', () => {
  const memory = parseMeminfo(MEMINFO);
  assert.equal(memory.totalBytes, 1000 * 1024);
  assert.equal(memory.usedBytes, 600 * 1024);
  assert.equal(memory.availableBytes, 400 * 1024);
  assert.equal(memory.cachedBytes, 225 * 1024);
  assert.equal(memory.swapUsedBytes, 200 * 1024);
});

test('parseNetDev sums non-loopback interfaces', () => {
  assert.deepEqual(parseNetDev(NETDEV), { rxBytes: 1000, txBytes: 2000 });
});

test('parsePs keeps pid, cpu, memory, RSS, and command name', () => {
  const rows = parsePs(PS);
  assert.equal(rows.length, 2);
  assert.deepEqual(rows[1], {
    pid: 42,
    cpu: 12.5,
    mem: 2.3,
    rssBytes: 5678 * 1024,
    name: 'chrome-headless'
  });
});

test('getSystemSnapshot returns live host metrics and deltas', async () => {
  const first = await getSystemSnapshot({});
  assert.equal(typeof first.snapshot.host.hostname, 'string');
  assert.ok(first.snapshot.cpu.cores > 0);
  assert.ok(first.snapshot.memory.totalBytes > 0);
  assert.ok(first.snapshot.disk.totalBytes > 0);
  assert.equal(first.snapshot.cpu.usage, null);
  assert.ok(Array.isArray(first.snapshot.processes));

  const second = await getSystemSnapshot({ previous: first.previous });
  assert.ok(second.snapshot.cpu.usage === null || (second.snapshot.cpu.usage >= 0 && second.snapshot.cpu.usage <= 100));
  assert.ok(second.snapshot.network.rxRate === null || second.snapshot.network.rxRate >= 0);
  assert.ok(second.snapshot.services.length >= 1);
});
