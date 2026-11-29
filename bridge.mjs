import { open, readFile, rename, unlink, writeFile } from 'node:fs/promises';
import { randomBytes, timingSafeEqual } from 'node:crypto';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { copilotLaunchUrl } from './github-link.mjs';
import { isOwner, Telegram } from './telegram.mjs';

const directory = dirname(fileURLToPath(import.meta.url));
const stateDirectory = process.env.TELEGRAM_BRIDGE_STATE_DIR || directory;
const statePath = join(stateDirectory, 'state.json');
const lockPath = process.env.TELEGRAM_BRIDGE_LOCK_PATH || join(stateDirectory, 'bridge.lock');
const credentials = JSON.parse(await readFile(join(stateDirectory, 'credentials.json'), 'utf8'));
if (typeof credentials.token !== 'string' || !credentials.token) {
  throw new Error('credentials.json must contain the Telegram bot token.');
}
const telegram = new Telegram(credentials.token);

let previousState;
try {
  previousState = JSON.parse(await readFile(statePath, 'utf8'));
} catch (error) {
  if (error.code !== 'ENOENT') throw error;
}

const state = {
  offset: Number.isSafeInteger(previousState?.offset) && previousState.offset >= 0 ? previousState.offset : 0,
  owner: previousState?.owner == null ? null : String(previousState.owner),
  pairingCode: previousState?.pairingCode || randomBytes(24).toString('base64url'),
};
if (state.owner !== null && !/^\d+$/.test(state.owner)) {
  throw new Error('state.json contains an invalid paired Telegram account.');
}
if (state.owner) state.pairingCode = '';

try {
  const inbox = JSON.parse(await readFile(join(stateDirectory, 'telegram-inbox.json'), 'utf8'));
  if (Number.isSafeInteger(inbox.offset) && inbox.offset >= 0) state.offset = Math.max(state.offset, inbox.offset);
} catch (error) {
  if (error.code !== 'ENOENT') throw error;
}

let saving = Promise.resolve();
function save() {
  const snapshot = JSON.stringify(state, null, 2) + '\n';
  saving = saving.catch(() => {}).then(async () => {
    await writeFile(`${statePath}.tmp`, snapshot, { mode: 0o600 });
    await rename(`${statePath}.tmp`, statePath);
  });
  return saving;
}

async function acquireLock() {
  try {
    const handle = await open(lockPath, 'wx', 0o600);
    await handle.writeFile(`${process.pid}\n`);
    await handle.close();
    return;
  } catch (error) {
    if (error.code !== 'EEXIST') throw error;
  }

  const pid = Number(await readFile(lockPath, 'utf8'));
  if (!Number.isSafeInteger(pid) || pid <= 0) throw new Error('The bridge lock file has an invalid process ID.');
  let running = false;
  try {
    process.kill(pid, 0);
    running = true;
  } catch (error) {
    if (error.code !== 'ESRCH') throw error;
  }
  if (running) throw new Error('The bridge is already running.');

  await unlink(lockPath);
  const handle = await open(lockPath, 'wx', 0o600);
  await handle.writeFile(`${process.pid}\n`);
  await handle.close();
}

async function send(text, extra = {}) {
  if (!state.owner) return;
  await telegram.send(state.owner, text, extra);
}

function helpText() {
  return 'Send a text task and I will prepare a GitHub Copilot session link. The link contains your message, so do not include secrets. Open it, choose a repository and Cloud if prompted, review the draft, then submit it in GitHub. Nothing is sent to Copilot until you submit.';
}

async function handle(update) {
  const message = update.message;
  if (!message || message.chat?.type !== 'private') return;

  const text = typeof message.text === 'string' ? message.text.trim() : '';
  if (!state.owner) {
    const match = text.match(/^\/start(?:@[\w]+)?(?:\s+(\S+))?\s*$/i);
    const candidate = Buffer.from(match?.[1] || '');
    const expected = Buffer.from(state.pairingCode);
    if (!match || candidate.length !== expected.length || !timingSafeEqual(candidate, expected)) return;
    if (message.from?.is_bot || String(message.chat.id) !== String(message.from?.id)) return;

    state.owner = String(message.from.id);
    state.pairingCode = '';
    await save();
    await send(`Connected. ${helpText()}`);
    return;
  }

  if (!isOwner(message, state.owner)) return;
  if (!text) {
    await send('This bridge only forwards text. Attachments and voice messages are not sent to GitHub.');
    return;
  }

  const [command] = text.split(/\s+/, 1);
  if (/^\/(?:start|help)(?:@[\w]+)?$/i.test(command)) {
    await send(helpText());
    return;
  }
  if (/^\/link(?:@[\w]+)?$/i.test(command)) {
    await send('Open a new GitHub Copilot session.', {
      reply_markup: { inline_keyboard: [[{ text: 'Open GitHub Copilot', url: copilotLaunchUrl() }]] },
    });
    return;
  }
  if (command.startsWith('/')) {
    await send('Unknown command. Send a task, use /link for a blank GitHub Copilot session, or /help for instructions.');
    return;
  }

  let url;
  try {
    url = copilotLaunchUrl(text);
  } catch (error) {
    if (!(error instanceof RangeError)) throw error;
    await send('This task is too long to fit in a GitHub session link. Shorten it and try again.');
    return;
  }
  await send('Your GitHub Copilot session draft is ready. The link contains your prompt; do not include secrets. Review it and submit it in GitHub.', {
    reply_markup: { inline_keyboard: [[{ text: 'Open GitHub Copilot', url }]] },
  });
}

const delay = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));
let stopping = false;
process.on('SIGINT', () => { stopping = true; });
process.on('SIGTERM', () => { stopping = true; });

await acquireLock();
try {
  await save();
  const me = await telegram.call('getMe');
  const expectedBot = process.env.TELEGRAM_BRIDGE_EXPECTED_BOT;
  if (expectedBot && me.username?.toLowerCase() !== expectedBot.toLowerCase()) {
    throw new Error('The configured credentials belong to a different Telegram bot.');
  }
  const webhook = await telegram.call('getWebhookInfo');
  if (webhook.url) throw new Error('This bot already has a webhook. Use a dedicated bot for this bridge.');
  await telegram.call('setMyCommands', { commands: [
    { command: 'help', description: 'How to use the GitHub Copilot link' },
    { command: 'link', description: 'Open a blank GitHub Copilot session' },
  ] });

  console.log(`Telegram bridge online: @${me.username}`);
  if (!state.owner) console.log(`Pair your account: https://t.me/${me.username}?start=${state.pairingCode}`);

  while (!stopping) {
    try {
      const updates = await telegram.call('getUpdates', {
        offset: state.offset,
        timeout: 30,
        allowed_updates: ['message'],
      });
      for (const update of updates) {
        await handle(update);
        state.offset = update.update_id + 1;
        await save();
        if (stopping) break;
      }
    } catch (error) {
      if (stopping) break;
      console.error(`Telegram polling failed: ${error.message}`);
      await delay(5_000);
    }
  }
} finally {
  await unlink(lockPath).catch(error => {
    if (error.code !== 'ENOENT') throw error;
  });
}
