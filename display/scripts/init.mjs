import crypto from 'node:crypto';
import os from 'node:os';
import path from 'node:path';
import { chmod, mkdir, readFile, writeFile } from 'node:fs/promises';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { obtainReadOnlyToken, testToken } from '../lib/oauth.mjs';

const execFileAsync = promisify(execFile);
const ENV_DIR = path.join(os.homedir(), '.config/agent-display');
const ENV_FILE = path.join(ENV_DIR, 'env');
const FORCE = process.argv.includes('--force');
const REFRESH = process.argv.includes('--refresh');
const QUIET = REFRESH || process.argv.includes('--quiet');
const REFRESH_WINDOW_MS = 7 * 24 * 60 * 60 * 1000;

function parseEnv(text) {
  const values = {};
  for (const line of text.split(/\r?\n/)) {
    const match = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$/);
    if (!match) continue;
    let value = match[2];
    if ((value.startsWith('"') && value.endsWith('"')) || (value.startsWith("'") && value.endsWith("'"))) {
      value = value.slice(1, -1);
    }
    values[match[1]] = value;
  }
  return values;
}

async function readExisting() {
  try { return parseEnv(await readFile(ENV_FILE, 'utf8')); } catch { return {}; }
}

async function serviceActive(unit) {
  try {
    const { stdout } = await execFileAsync('systemctl', ['--user', 'is-active', unit], { timeout: 5000 });
    return stdout.trim() === 'active';
  } catch {
    return false;
  }
}

function sessionIdFromToken(token) {
  const parts = String(token || '').split('.');
  // T3 session tokens are base64url(payload).base64url(signature); some
  // older tokens are standard three-part JWTs.
  const payloadPart = parts.length === 3 ? parts[1] : parts.length === 2 ? parts[0] : null;
  if (!payloadPart) return null;
  try {
    const payload = JSON.parse(Buffer.from(payloadPart, 'base64url').toString('utf8'));
    return payload.sid || payload.sessionId || null;
  } catch {
    return null;
  }
}

async function revokeOldSession(token) {
  const sessionId = sessionIdFromToken(token);
  if (!sessionId) return false;
  try {
    await execFileAsync('t3', ['auth', 'session', 'revoke', sessionId], {
      timeout: 15_000,
      env: { ...process.env, HOME: os.homedir() }
    });
    return true;
  } catch (error) {
    console.log(`could not revoke the previous T3 session: ${error.message}`);
    return false;
  }
}

async function restart(unit) {
  if (!(await serviceActive(unit))) return false;
  await execFileAsync('systemctl', ['--user', 'restart', unit], { timeout: 20_000 });
  return true;
}

const existing = await readExisting();
const mcpUrl = existing.T3_MCP_URL || process.env.T3_MCP_URL || 'http://127.0.0.1:3773/mcp';
const port = Number(existing.PORT || process.env.PORT || 8787);

const oldDisplayToken = existing.DISPLAY_TOKEN || '';
const displayToken = FORCE || !oldDisplayToken
  ? crypto.randomBytes(32).toString('hex')
  : oldDisplayToken;

const oldT3Token = existing.T3_MCP_BEARER_TOKEN || '';
const oldExpires = Date.parse(existing.T3_MCP_TOKEN_EXPIRES_AT || '');
const expiresSoon = Number.isFinite(oldExpires) && oldExpires - Date.now() < REFRESH_WINDOW_MS;

let t3Token = oldT3Token;
let tokenIsValid = false;
if (oldT3Token && !FORCE) {
  try {
    await testToken(mcpUrl, oldT3Token);
    tokenIsValid = true;
  } catch {
    tokenIsValid = false;
  }
}

let tokenChanged = false;
let tokenExpires = existing.T3_MCP_TOKEN_EXPIRES_AT || '';
let clientId = existing.T3_MCP_CLIENT_ID || '';
let redirectUri = existing.T3_MCP_REDIRECT_URI || '';
let scope = existing.T3_MCP_TOKEN_SCOPE || 'orchestration:read';
let method = existing.T3_MCP_TOKEN_METHOD || '';

const needsNewToken = FORCE || !tokenIsValid || expiresSoon;
if (needsNewToken) {
  if (REFRESH) console.log('T3 MCP token is missing, invalid, or expiring; requesting a new read-only token');
  const result = await obtainReadOnlyToken({
    mcpUrl,
    port,
    clientId: FORCE ? undefined : clientId || undefined,
    label: 'agent-display',
    log: QUIET ? () => {} : message => console.log(message)
  });
  t3Token = result.token;
  clientId = result.clientId;
  redirectUri = result.redirectUri;
  scope = result.scope;
  method = result.method;
  tokenExpires = result.expiresIn
    ? new Date(Date.now() + result.expiresIn * 1000).toISOString()
    : '';
  tokenChanged = t3Token !== oldT3Token;
}

const displayTokenChanged = displayToken !== oldDisplayToken;

if (REFRESH && !tokenChanged && !displayTokenChanged) {
  console.log(`T3 MCP token still valid until ${tokenExpires || 'unknown'} — nothing to do`);
  process.exit(0);
}

const values = {
  ...existing,
  DISPLAY_TOKEN: displayToken,
  T3_MCP_URL: mcpUrl,
  T3_MCP_BEARER_TOKEN: t3Token,
  T3_MCP_CLIENT_ID: clientId,
  T3_MCP_REDIRECT_URI: redirectUri,
  T3_MCP_TOKEN_EXPIRES_AT: tokenExpires,
  T3_MCP_TOKEN_SCOPE: scope,
  T3_MCP_TOKEN_METHOD: method,
  PORT: String(port)
};

await mkdir(ENV_DIR, { recursive: true, mode: 0o700 });
const lines = [
  '# agent-display / T3 tactical board',
  '# Generated by display/scripts/init.mjs. Do not commit this file.',
  ...Object.entries(values)
    .filter(([, value]) => value !== undefined && value !== null && value !== '')
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, value]) => `${key}=${value}`)
];
await writeFile(ENV_FILE, lines.join('\n') + '\n', { mode: 0o600 });
await chmod(ENV_FILE, 0o600);

const revokedOld = tokenChanged && oldT3Token ? await revokeOldSession(oldT3Token) : false;
const restartedBoard = tokenChanged || displayTokenChanged ? await restart('agent-display.service') : false;
const restartedTunnel = displayTokenChanged ? await restart('agent-display-tunnel.service') : false;

if (QUIET) {
  console.log(`wrote ${ENV_FILE}; T3 token ${tokenChanged ? 'refreshed' : 'unchanged'}; board ${restartedBoard ? 'restarted' : 'not running'}`);
  process.exit(0);
}

console.log(`wrote ${ENV_FILE} (mode 600)`);
console.log(`T3 MCP token: ${tokenChanged ? 'obtained via OAuth (read-only)' : 'kept and verified'}`);
if (tokenExpires) console.log(`T3 MCP expires: ${tokenExpires}`);
console.log(`board restarted: ${restartedBoard ? 'yes' : 'no (service not running)'}`);
if (displayTokenChanged) console.log(`tunnel restarted: ${restartedTunnel ? 'yes' : 'no (service not running)'}`);
console.log('');
console.log(`local board:  http://127.0.0.1:${port}/d/${displayToken}/#live`);
console.log(`pair path:    /d/${displayToken}/#live`);
console.log('');
console.log('Next: node scripts/tunnel.mjs   (or install the systemd units)');
