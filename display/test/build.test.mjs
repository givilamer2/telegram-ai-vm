import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { build } from '../scripts/build.mjs';

test('build injects the live themes and enabled-only navigation', async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'agent-display-build-'));
  try {
    const out = path.join(dir, 'index.html');
    const result = await build({ out });
    const html = await readFile(out, 'utf8');
    assert.ok(result.bytes > 1_000_000);

    for (const id of ['live', 'sys', 'neural', 'hq']) {
      assert.match(html, new RegExp(`<div class="th-host" id="host-${id}" hidden></div>`));
      assert.match(html, new RegExp(`<template id="tpl-${id}">`));
      assert.match(html, new RegExp(`data-theme-id="${id}"`));
    }
    assert.match(html, /function mountLive\(host, SR\)/);
    assert.match(html, /function mountSys\(host, SR\)/);
    assert.match(html, /function mountNeural\(host, SR\)/);
    assert.match(html, /function mountHQ\(host, SR\)/);
    assert.doesNotMatch(html, /host-neural-live|tpl-neural-live|mountNeuralLive/);
    assert.match(html, /id === 'neural-live'\) id = 'neural';/);
    assert.match(html, /const ORDER = \['live', 'sys', 'neural', 'hq'\]/);
    assert.match(html, /const ENABLED = new Set\(ORDER\);/);
    assert.match(html, /if \(!THEMES\[id\] \|\| !ENABLED\.has\(id\)\) id = 'live';/);
    assert.match(html, /const startTheme = start === 'neural-live' \? 'neural' : start;/);
    assert.match(html, /show\(THEMES\[startTheme\] \? startTheme : 'live'\);/);

    assert.match(html, /agent-series-next/);
    assert.match(html, /data-series-next/);
    assert.match(html, /NEXT TO CHANGE PAGES/);
    assert.doesNotMatch(html, /doubleTapBlocked|lastTap/);
    assert.match(html, /AGENT DISPLAY/);

    assert.match(html, /NEURAL · Live Neural Ring/);
    assert.match(html, /LIVE T3 ADAPTER/);
    assert.match(html, /camPointers/);
    assert.match(html, /data-act="zin"/);
    assert.match(html, /clamp\(cam\.zoom \/ 1\.32, \.30, 3\.2\)/);
    assert.match(html, /NEURAL CLUSTERS/);
    assert.match(html, /HQ · T3 Operations Office/);
    assert.match(html, /hqLive/);
    assert.match(html, /hqlDone/);
    assert.match(html, /hqlZoomIn/);
    assert.match(html, /pinchDist/);
    assert.match(html, /DRG\.zoom = clamp\(DRG\.zoom \* Math\.exp\(e\.deltaY \* 0\.0012\), 0\.20, 1\.8\)/);
    assert.match(html, /disableVerticalSwipes/);
    assert.match(html, /host\.__panBy/);
    assert.match(html, /TWO-FINGER ZOOM \/ ROTATE/);
    assert.match(html, /hq-worker/);
    assert.match(html, /host\.__rotateBy/);
    assert.match(html, /ONE-FINGER PAN/);
    assert.match(html, /hqlWorker/);
    assert.match(html, /LIVE FEED/);
    assert.match(html, /\.tcard\[data-theme-id="ops"\]/);
    assert.match(html, /13 · Next/);

    assert.match(html, /tgWebAppData=/);
    assert.match(html, /telegram-web-app\.js/);
    assert.match(html, /referrer" content="no-referrer"/);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
