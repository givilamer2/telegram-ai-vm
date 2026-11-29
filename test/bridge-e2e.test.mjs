import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { spawn, execFile } from 'node:child_process';
import { promisify } from 'node:util';

const execute = promisify(execFile);
const owner = '424242';
const token = 'test-token';

async function copilotAuthenticated() {
  if (process.env.GH_TOKEN || process.env.GITHUB_TOKEN || process.env.COPILOT_GITHUB_TOKEN) return true;
  try {
    const { stdout } = await execute('gh', ['auth', 'token'], { windowsHide: true, timeout: 15_000 });
    return Boolean(stdout.trim());
  } catch {
    return false;
  }
}

function update(id, text) {
  return {
    update_id: id,
    message: {
      message_id: id,
      date: Math.floor(Date.now() / 1000),
      chat: { id: Number(owner), type: 'private' },
      from: { id: Number(owner), is_bot: false, first_name: 'Test' },
      text,
    },
  };
}

test('a paired Telegram message reaches the Copilot bridge and produces a reply', { timeout: 180_000 }, async t => {
  if (!await copilotAuthenticated()) {
    t.skip('GitHub Copilot authentication is not available in this environment.');
    return;
  }
  const state = await mkdtemp(join(tmpdir(), 'telegram-bridge-e2e-'));
  t.after(() => rm(state, { recursive: true, force: true }));
  await writeFile(join(state, 'credentials.json'), JSON.stringify({ token }));
  await writeFile(join(state, 'config.json'), JSON.stringify({
    workspace: state, projectRoot: state, defaultPermission: 'full', timeZone: 'Europe/Berlin',
  }));
  await writeFile(join(state, 'state.json'), JSON.stringify({
    offset: 0, owner, pairingCode: '', pendingPrompts: [], schedules: [],
    backend: 'copilot-sdk', threadId: null, settings: { model: 'fusion', fusionTier: 'standard' },
  }));

  const sent = [];
  let delivered = false;
  const server = createServer(async (request, response) => {
    let body = '';
    for await (const chunk of request) body += chunk;
    const payload = body ? JSON.parse(body) : {};
    const method = request.url.split('/').at(-1);
    response.setHeader('content-type', 'application/json');
    if (method === 'getMe') {
      response.end(JSON.stringify({ ok: true, result: { id: 1, is_bot: true, username: 'test_bridge_bot' } }));
    } else if (method === 'getWebhookInfo') {
      response.end(JSON.stringify({ ok: true, result: { url: '' } }));
    } else if (method === 'getUpdates') {
      if (!delivered) {
        delivered = true;
        response.end(JSON.stringify({ ok: true, result: [update(1, 'Reply with exactly: e2e-ok')] }));
      } else {
        await new Promise(resolve => setTimeout(resolve, 500));
        response.end(JSON.stringify({ ok: true, result: [] }));
      }
    } else if (method === 'sendMessage') {
      sent.push(payload.text);
      response.end(JSON.stringify({ ok: true, result: { message_id: sent.length } }));
    } else {
      response.end(JSON.stringify({ ok: true, result: true }));
    }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => server.close());
  const { port } = server.address();

  const child = spawn(process.execPath, ['bridge.mjs'], {
    cwd: process.cwd(),
    env: {
      ...process.env,
      TELEGRAM_BRIDGE_STATE_DIR: state,
      TELEGRAM_BRIDGE_LOCK_PATH: join(state, 'bridge.lock'),
      TELEGRAM_BRIDGE_API_BASE: `http://127.0.0.1:${port}`,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let output = '';
  child.stdout.on('data', chunk => { output += chunk; });
  child.stderr.on('data', chunk => { output += chunk; });
  t.after(() => child.kill());

  const deadline = Date.now() + 170_000;
  while (Date.now() < deadline && !sent.some(text => text.includes('e2e-ok'))) {
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  child.kill();
  assert.ok(output.includes('Telegram bridge online'), output);
  assert.ok(sent.some(text => text.includes('e2e-ok')), `No Copilot reply. Sent: ${JSON.stringify(sent)}\n${output}`);
  const saved = JSON.parse(await readFile(join(state, 'state.json'), 'utf8'));
  assert.equal(saved.owner, owner);
});
