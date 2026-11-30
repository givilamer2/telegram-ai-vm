import { readFile, writeFile, mkdir } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const VENDOR = path.join(ROOT, 'vendor/agent-display/index.html');
const TEMPLATE = path.join(ROOT, 'src/live-theme.html');
const SCRIPT = path.join(ROOT, 'src/live-theme.js');
const SYS_TEMPLATE = path.join(ROOT, 'src/sys-theme.html');
const SYS_SCRIPT = path.join(ROOT, 'src/sys-theme.js');
const NEURAL_TEMPLATE = path.join(ROOT, 'src/neural-original.template.html');
const NEURAL_CODE = path.join(ROOT, 'src/neural-original.code.js');
const NEURAL_ADAPTER = path.join(ROOT, 'src/neural-live-adapter.js');
const MOBILE_SWIPE = path.join(ROOT, 'src/mobile-swipe.js');
const MOBILE_TOOLBAR = path.join(ROOT, 'src/mobile-toolbar.js');
const HQ_LIVE = path.join(ROOT, 'src/hq-live.js');
const OUT = path.join(ROOT, 'dist/index.html');

const LIVE_CARD = `<button class="tcard" type="button" data-theme-id="live"><span class="sw" style="border:1px solid #1d3b45;background:radial-gradient(circle at 50% 50%,#38f2a0 0 2px,transparent 2.5px),linear-gradient(90deg,transparent 7px,rgba(73,230,245,.8) 7px 8px,transparent 8px 16px,rgba(73,230,245,.35) 16px 17px,transparent 17px),repeating-linear-gradient(0deg,transparent 0 7px,rgba(73,230,245,.12) 7px 8px),#07131a" aria-hidden="true"></span><span class="tn"><b>LIVE · T3 Tactical Board</b><small>Real environments · projects · threads · pending work</small></span><em>CURRENT</em></button>`;
const SYS_CARD = `<button class="tcard" type="button" data-theme-id="sys"><span class="sw" style="border:1px solid #1d3b45;background:linear-gradient(90deg,transparent 8px,#49e6f5 8px 9px,transparent 9px 18px,#38f2a0 18px 19px,transparent 19px 28px,#a78bfa 28px 29px,transparent 29px 38px),linear-gradient(0deg,transparent 26px,#16303a 26px 27px,transparent 27px),#07131a" aria-hidden="true"></span><span class="tn"><b>SYS · VM Telemetry</b><small>CPU · memory · disk · network · processes · services</small></span><em>CURRENT</em></button>`;
const NEXT_CARD = `<div class="tcard next" aria-disabled="true"><span class="sw sw-next" aria-hidden="true"></span><span class="tn"><b>13 · Next</b><small>Series placeholder</small></span></div>`;

function replaceOnce(source, search, replacement, label) {
  const index = source.indexOf(search);
  if (index < 0) throw new Error(`build: marker not found: ${label}`);
  if (source.indexOf(search, index + search.length) >= 0) {
    throw new Error(`build: marker is not unique: ${label}`);
  }
  return source.slice(0, index) + replacement + source.slice(index + search.length);
}

export async function build({ vendor = VENDOR, template = TEMPLATE, script = SCRIPT, sysTemplate = SYS_TEMPLATE, sysScript = SYS_SCRIPT, out = OUT } = {}) {
  const [base, liveTemplate, liveScript, sysTemplateText, sysScriptText, neuralTemplate, neuralCode, neuralAdapter, mobileSwipe, mobileToolbar, hqLive] = await Promise.all([
    readFile(vendor, 'utf8'),
    readFile(template, 'utf8'),
    readFile(script, 'utf8'),
    readFile(sysTemplate, 'utf8'),
    readFile(sysScript, 'utf8'),
    readFile(NEURAL_TEMPLATE, 'utf8'),
    readFile(NEURAL_CODE, 'utf8'),
    readFile(NEURAL_ADAPTER, 'utf8'),
    readFile(MOBILE_SWIPE, 'utf8'),
    readFile(MOBILE_TOOLBAR, 'utf8'),
    readFile(HQ_LIVE, 'utf8')
  ]);

  let html = base;

  // Keep the original NEURAL RING theme and its Three.js scene. The patched
  // files are still the same theme, with live T3 data and mobile camera fixes.
  const templateStart = base.indexOf('<template id="tpl-neural">');
  const templateEnd = base.indexOf('</template>', templateStart) + '</template>'.length;
  if (templateStart < 0 || templateEnd < templateStart) throw new Error('build: original neural template not found');
  const originalNeuralTemplate = base.slice(templateStart, templateEnd);
  const codeStart = base.indexOf('function mountNeural(host, SR)');
  const codeEnd = base.indexOf('/* ===== 主题 04 · FACTORY', codeStart);
  if (codeStart < 0 || codeEnd < codeStart) throw new Error('build: original mountNeural not found');
  const originalNeuralCode = base.slice(codeStart, codeEnd);
  if (!neuralCode.includes('/*__LIVE_T3_ADAPTER__*/')) throw new Error('build: live adapter marker missing');
  const patchedNeuralCode = neuralCode.replace('/*__LIVE_T3_ADAPTER__*/', neuralAdapter.trim());
  html = replaceOnce(html, originalNeuralTemplate, neuralTemplate.trim(), 'neural template');
  html = replaceOnce(html, originalNeuralCode, patchedNeuralCode + '\n\n', 'neural mount');

  html = replaceOnce(html, '<head>', `<head>
<meta name="referrer" content="no-referrer">
<meta name="theme-color" content="#04070a">
<script src="https://telegram.org/js/telegram-web-app.js"></script>`, 'head');

  html = replaceOnce(html, '<title>Agent 战术大屏</title>', '<title>T3 · Tactical Board</title>', 'title');

  html = replaceOnce(
    html,
    '</style>\n\n<div class="th-host" id="host-ops"',
    '</style>\n<style>.pk-h b{white-space:nowrap}.pk-h span{white-space:nowrap;min-width:0;overflow:hidden;text-overflow:ellipsis}.tcard[data-theme-id="ops"],.tcard[data-theme-id="spider"],.tcard[data-theme-id="factory"],.tcard[data-theme-id="nebula"],.tcard[data-theme-id="forge"],.tcard[data-theme-id="works"],.tcard[data-theme-id="ion"],.tcard[data-theme-id="park"],.tcard.next{display:none!important}#mobile-theme-bar{position:fixed;right:12px;bottom:calc(12px + env(safe-area-inset-bottom,0px));z-index:40;display:flex;gap:6px;font-family:var(--mono)}#mobile-theme-bar[hidden]{display:none!important}#mobile-theme-bar button{appearance:none;border:1px solid rgba(73,230,245,.45);background:rgba(5,12,17,.88);color:#b9d6d3;border-radius:3px;padding:7px 9px;font:700 8px/1 var(--mono);letter-spacing:.14em;cursor:pointer;box-shadow:0 8px 24px rgba(0,0,0,.35);-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px)}#mobile-theme-bar button:hover,#mobile-theme-bar button:focus-visible{border-color:#49e6f5;color:#e8f7f3;outline:none}</style>\n\n<div class="th-host" id="host-ops"',
    'picker header style'
  );

  html = replaceOnce(
    html,
    '<div class="th-host" id="host-hq" hidden></div>',
    '<div class="th-host" id="host-hq" hidden></div>\n<div class="th-host" id="host-live" hidden></div>\n<div class="th-host" id="host-sys" hidden></div>',
    'theme host'
  );

  html = replaceOnce(
    html,
    '<b id="pkT">AGENT 战术大屏</b><span>THEME SERIES · 主题</span>',
    '<b id="pkT">AGENT DISPLAY</b><span>THEME SERIES</span>',
    'picker heading'
  );
  html = replaceOnce(
    html,
    '<div class="pk-f"><span>按 T 键直接轮换主题 · 选择会被记住</span><span>DEVELOPED BY @赛博老爸</span></div>',
    '<div class="pk-f"><span>DOUBLE-TAP LEFT / RIGHT TO SWITCH · T TO CYCLE</span><span>DEVELOPED BY @赛博老爸</span></div>',
    'picker footer'
  );
  const neuralCard = '<button class="tcard" type="button" data-theme-id="neural"><span class="sw sw-neural" aria-hidden="true"></span><span class="tn"><b>NEURAL · Live Neural Ring</b><small>Real T3 projects and threads · drag · pinch · double-tap</small></span><em>当前</em></button>';
  html = replaceOnce(
    html,
    '<b>03 · NEURAL 神经星环</b><small>13 个神经团 · 突触脉冲派单 · HUD 星环</small>',
    '<b>NEURAL · Live Neural Ring</b><small>Real T3 projects and threads · drag · pinch · double-tap</small>',
    'neural card'
  );
  html = replaceOnce(html, neuralCard, `${LIVE_CARD}\n   ${SYS_CARD}\n   ${neuralCard}`, 'picker card order');
  html = html.replaceAll('<em>当前</em>', '<em>CURRENT</em>');
  html = replaceOnce(
    html,
    '<b>10 · HQ 智能总部</b><small>回字形总部沙盘 · 中央总经理办公室 · 点 Chief 派任务、点 HR 管人员</small>',
    '<b>HQ · T3 Operations Office</b><small>Live T3 projects and threads in the original 3D headquarters</small>',
    'hq card'
  );

  html = replaceOnce(
    html,
    '<div class="tcard next" aria-disabled="true"><span class="sw sw-next" aria-hidden="true"></span><span class="tn"><b>11 · 下一款</b><small>系列主题筹备中</small></span></div>',
    `${NEXT_CARD}`,
    'picker card'
  );

  html = replaceOnce(
    html,
    '\n<script>\n/* ===== 主题 01 · OPS 纸面工程 ===== */',
    `\n<template id="tpl-live">\n${liveTemplate.trim()}\n</template>\n\n<template id="tpl-sys">\n${sysTemplateText.trim()}\n</template>\n\n<script>\n/* ===== 主题 01 · OPS 纸面工程 ===== */`,
    'live template'
  );

  html = replaceOnce(
    html,
    "hq:     {host: 'host-hq',     tpl: 'tpl-hq',     mount: mountHQ}\n  };",
    "hq:     {host: 'host-hq',     tpl: 'tpl-hq',     mount: mountHQ},\n    live:   {host: 'host-live',   tpl: 'tpl-live',   mount: mountLive},\n    sys:    {host: 'host-sys',    tpl: 'tpl-sys',    mount: mountSys}\n  };",
    'theme registry'
  );

  html = replaceOnce(
    html,
    "const ORDER = ['ops', 'spider', 'neural', 'factory', 'nebula', 'forge', 'works', 'ion', 'park', 'hq'], KEY = 'agent-series-theme';",
    "const ORDER = ['live', 'sys', 'neural', 'hq'], KEY = 'agent-series-theme';\n  const ENABLED = new Set(ORDER);",
    'theme order'
  );

  html = replaceOnce(html, "if (!THEMES[id]) id = 'spider';", "if (id === 'neural-live') id = 'neural';\n  if (!THEMES[id] || !ENABLED.has(id)) id = 'live';", 'fallback');

  // Telegram appends #tgWebAppData=... to Mini App URLs. Do not overwrite it
  // with the theme id; the theme is still stored in localStorage.
  html = replaceOnce(
    html,
    "try { if (location.hash.slice(1) !== id) history.replaceState(null, '', '#' + id); } catch (e) { /* 预览环境可能不让改地址 */ }",
    "try { if (!/tgWebAppData=/.test(location.hash) && location.hash.slice(1) !== id) history.replaceState(null, '', '#' + id); } catch (e) { /* 预览环境可能不让改地址 */ }",
    'telegram hash'
  );
  html = replaceOnce(html, "show(THEMES[start] ? start : 'spider');", "const startTheme = start === 'neural-live' ? 'neural' : start;\n  show(THEMES[startTheme] ? startTheme : 'live');", 'default theme');

  html = replaceOnce(
    html,
    "    cur = id;\n    document.documentElement.dataset.series = id;",
    "    cur = id;\n    document.documentElement.dataset.series = id;\n    window.dispatchEvent(new CustomEvent('agent-series-theme', { detail: id }));",
    'theme event'
  );

  html = replaceOnce(
    html,
    "  window.addEventListener('hashchange', () => { const h = location.hash.slice(1); if (THEMES[h] && h !== cur) show(h); });",
    "  window.addEventListener('hashchange', () => { let h = location.hash.slice(1); if (h === 'neural-live') h = 'neural'; if (THEMES[h] && h !== cur) show(h); });\n\n" + mobileSwipe.trim(),
    'mobile swipe'
  );

  html = replaceOnce(
    html,
    '/* ================= 系列外壳：挂载主题、切换、记住选择 ================= */',
    `${liveScript.trim()}\n\n${sysScriptText.trim()}\n\n/* ================= 系列外壳：挂载主题、切换、记住选择 ================= */`,
    'live script'
  );

  html = replaceOnce(
    html,
    '</script>\n\n</body></html>',
    '</script>\n\n<script>\n' + mobileToolbar.trim() + '\n</script>\n\n</body></html>',
    'mobile toolbar'
  );

  html = replaceOnce(html, '</body></html>', '<script>\n' + hqLive.trim() + '\n</script>\n</body></html>', 'hq live');
  html = replaceOnce(html, 'DRG.zoom = clamp(DRG.zoom * Math.exp(e.deltaY * 0.0012), 0.35, 1.8);', 'DRG.zoom = clamp(DRG.zoom * Math.exp(e.deltaY * 0.0012), 0.20, 1.8);', 'hq zoom range');

  await mkdir(path.dirname(out), { recursive: true });
  await writeFile(out, html, 'utf8');
  return { out, bytes: Buffer.byteLength(html) };
}

if (process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url) {
  const result = await build();
  console.log(`built ${path.relative(process.cwd(), result.out)} (${(result.bytes / 1024).toFixed(0)} KiB)`);
}
