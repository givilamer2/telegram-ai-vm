import os from 'node:os';
import path from 'node:path';
import { access, chmod, mkdir, readFile, readdir, writeFile } from 'node:fs/promises';
import { spawn } from 'node:child_process';
import { existsSync } from 'node:fs';

for (const envFile of [path.join(os.homedir(), '.config/agent-display/env'), path.join(process.cwd(), '.env')]) {
  if (!existsSync(envFile)) continue;
  try { process.loadEnvFile(envFile); } catch (error) { console.error(`env: ${error.message}`); }
}

const PORT = Number(process.env.PORT || 8787);
const DISPLAY_TOKEN = process.env.DISPLAY_TOKEN || '';
const TELEGRAM_BOT_TOKEN = process.env.TELEGRAM_BOT_TOKEN || '';
const OWNER_ID = process.env.DISPLAY_OWNER_ID || '';
const MENU_TEXT = (process.env.MENU_TEXT || 'T3 Board').slice(0, 64);
const PUBLIC_URL = (process.env.PUBLIC_URL || '').replace(/\/+$/, '');
const TUNNEL_TOKEN = process.env.TUNNEL_TOKEN || '';
const STATE_DIR = path.join(os.homedir(), '.local/state/agent-display');
const TELEGRAM_STATE = path.join(STATE_DIR, 'telegram.json');

function log(message) {
  console.log(`[${new Date().toISOString()}] ${message}`);
}

async function resolveCloudflared() {
  const candidates = [
    process.env.CLOUDFLARED_BIN,
    path.join(os.homedir(), '.local/bin/cloudflared'),
    '/usr/local/bin/cloudflared',
    '/usr/bin/cloudflared'
  ].filter(Boolean);
  for (const candidate of candidates) {
    try { await access(candidate); return candidate; } catch { /* next */ }
  }
  const tools = path.join(os.homedir(), '.t3/tools/cloudflared');
  try {
    const versions = await readdir(tools, { withFileTypes: true });
    for (const version of versions.filter(entry => entry.isDirectory()).sort((a, b) => b.name.localeCompare(a.name))) {
      for (const arch of ['linux-arm64', 'linux-amd64']) {
        const candidate = path.join(tools, version.name, arch, 'cloudflared');
        try { await access(candidate); return candidate; } catch { /* next */ }
      }
    }
  } catch { /* tools directory absent */ }
  return 'cloudflared';
}

async function writeState(baseUrl, mode) {
  await mkdir(STATE_DIR, { recursive: true, mode: 0o700 });
  const clean = baseUrl.replace(/\/+$/, '');
  const pairUrl = DISPLAY_TOKEN ? `${clean}/d/${DISPLAY_TOKEN}/#live` : clean;
  const json = {
    baseUrl: clean,
    pairUrl,
    mode,
    startedAt: new Date().toISOString(),
    pid: process.pid
  };
  await writeFile(path.join(STATE_DIR, 'public-url'), clean + '\n', { mode: 0o644 });
  await writeFile(path.join(STATE_DIR, 'public-url.json'), JSON.stringify(json, null, 2) + '\n', { mode: 0o600 });
  await chmod(path.join(STATE_DIR, 'public-url.json'), 0o600);
  log(`public base: ${clean}`);
  log(`pair path:   /d/<redacted>/#live`);
  return pairUrl;
}

let lastMenuUrl = '';

async function telegram(method, body) {
  const response = await fetch(`https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/${method}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(15_000)
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok || !payload.ok) {
    throw new Error(`${method}: ${payload.description || response.status}`);
  }
  return payload.result;
}

async function readTelegramState() {
  try { return JSON.parse(await readFile(TELEGRAM_STATE, 'utf8')); } catch { return {}; }
}

async function writeTelegramState(state) {
  await mkdir(STATE_DIR, { recursive: true, mode: 0o700 });
  await writeFile(TELEGRAM_STATE, JSON.stringify(state, null, 2) + '\n', { mode: 0o600 });
  await chmod(TELEGRAM_STATE, 0o600);
}

async function publishMenu(pairUrl) {
  if (!TELEGRAM_BOT_TOKEN || !pairUrl) return;
  // Telegram appends its own launch payload to the fragment; keep the Mini App
  // URL clean and let the board default to LIVE.
  const launchUrl = pairUrl.replace(/#.*$/, '');
  if (launchUrl === lastMenuUrl) return;
  const menuButton = { type: 'web_app', text: MENU_TEXT, web_app: { url: launchUrl } };
  const markup = { inline_keyboard: [[{ text: 'Open T3 Board', web_app: { url: launchUrl } }]] };
  try {
    if (OWNER_ID) {
      // The assistant's Telegram runtime owns the global commands menu. A
      // per-chat web_app button survives that and is the one the owner sees.
      await telegram('setChatMenuButton', { chat_id: OWNER_ID, menu_button: menuButton });
      const state = await readTelegramState();
      let messageId = state.chatId === OWNER_ID ? state.messageId : null;
      if (messageId) {
        try {
          await telegram('editMessageReplyMarkup', {
            chat_id: OWNER_ID,
            message_id: messageId,
            reply_markup: markup
          });
        } catch (error) {
          // Telegram returns 400 "message is not modified" when the URL is
          // unchanged (e.g. a named tunnel). That is success, not a stale
          // message: do not send a duplicate.
          if (!/message is not modified/i.test(error.message)) messageId = null;
        }
      }
      if (!messageId) {
        const sent = await telegram('sendMessage', {
          chat_id: OWNER_ID,
          text: '🛰 T3 Tactical Board is live. Tap below to open. Inside, press T (desktop) or use the theme picker for SYS.',
          disable_web_page_preview: true,
          reply_markup: markup
        });
        messageId = sent.message_id;
      }
      await writeTelegramState({ chatId: OWNER_ID, messageId, updatedAt: new Date().toISOString() });
      lastMenuUrl = launchUrl;
      log(`telegram per-chat menu button and message ${messageId} updated`);
    } else {
      await telegram('setChatMenuButton', { menu_button: menuButton });
      lastMenuUrl = launchUrl;
      log(`telegram default menu button set to ${MENU_TEXT}`);
    }
  } catch (error) {
    log(`telegram publish failed: ${error.message}`);
  }
}

const bin = await resolveCloudflared();
const args = TUNNEL_TOKEN
  ? ['tunnel', '--no-autoupdate', '--loglevel', 'info', 'run']
  : ['tunnel', '--no-autoupdate', '--loglevel', 'info', '--url', `http://127.0.0.1:${PORT}`];
const env = { ...process.env, HOME: os.homedir() };
if (TUNNEL_TOKEN) env.TUNNEL_TOKEN = TUNNEL_TOKEN;

log(`starting ${bin} ${args.filter(arg => !arg.includes('TUNNEL_TOKEN')).join(' ')}`);
const child = spawn(bin, args, { env, stdio: ['ignore', 'pipe', 'pipe'] });

let announcedPublic = false;

function handleLine(line) {
  const text = String(line);
  if (text.trim()) log(text.trim());
  const match = text.match(/https:\/\/[a-z0-9-]+\.trycloudflare\.com/i);
  if (match && !announcedPublic) {
    announcedPublic = true;
    void writeState(match[0], 'quick').then(publishMenu).catch(error => log(`state: ${error.message}`));
  }
}

function pipeLines(stream) {
  let buffer = '';
  stream.setEncoding('utf8');
  stream.on('data', chunk => {
    buffer += chunk;
    const lines = buffer.split(/\r?\n/);
    buffer = lines.pop() || '';
    for (const line of lines) handleLine(line);
  });
  stream.on('end', () => { if (buffer) handleLine(buffer); });
}

pipeLines(child.stdout);
pipeLines(child.stderr);

if (PUBLIC_URL) {
  const base = PUBLIC_URL;
  void writeState(base, TUNNEL_TOKEN ? 'named' : 'configured').then(publishMenu).catch(error => log(`state: ${error.message}`));
}

child.on('error', error => {
  log(`cloudflared error: ${error.message}`);
  process.exitCode = 1;
});

child.on('exit', (code, signal) => {
  log(`cloudflared exited (${signal || code})`);
  process.exit(code || 1);
});

function shutdown(signal) {
  log(`${signal}: stopping cloudflared`);
  child.kill('SIGTERM');
  setTimeout(() => process.exit(0), 3000).unref();
}
process.on('SIGTERM', () => shutdown('SIGTERM'));
process.on('SIGINT', () => shutdown('SIGINT'));
