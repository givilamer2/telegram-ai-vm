import crypto from 'node:crypto';
import os from 'node:os';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { McpClient, resolveT3Bin } from './t3.mjs';

const execFileAsync = promisify(execFile);

function baseUrl(mcpUrl) {
  return mcpUrl.replace(/\/+$/, '').replace(/\/mcp$/, '');
}

async function postJson(url, body) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(20_000)
  });
  const text = await response.text();
  let parsed;
  try { parsed = JSON.parse(text); } catch { parsed = null; }
  if (!response.ok) {
    const message = parsed?.message || parsed?.error_description || parsed?.error || text.slice(0, 300);
    throw new Error(`${new URL(url).pathname} failed (${response.status}): ${message}`);
  }
  if (!parsed) throw new Error(`${new URL(url).pathname} returned unreadable JSON`);
  return parsed;
}

async function createPairingCredential(label) {
  const bin = await resolveT3Bin();
  const { stdout } = await execFileAsync(bin, [
    'auth', 'pairing', 'create',
    '--scope', 'orchestration:read',
    '--ttl', '10m',
    '--label', label,
    '--json'
  ], {
    timeout: 20_000,
    maxBuffer: 1024 * 1024,
    env: { ...process.env, HOME: os.homedir() }
  });
  const parsed = JSON.parse(stdout);
  if (!parsed.credential) throw new Error('t3 auth pairing create returned no credential');
  return parsed;
}

export async function obtainReadOnlyToken({ mcpUrl, port = 8787, clientId, label = 'agent-display', log = () => {} }) {
  const base = baseUrl(mcpUrl);
  const redirectUri = `http://127.0.0.1:${port}/oauth/callback`;

  let resolvedClientId = clientId;
  if (!resolvedClientId) {
    const registration = await postJson(`${base}/oauth/mcp/register`, {
      client_name: 'T3 Tactical Board',
      redirect_uris: [redirectUri],
      token_endpoint_auth_method: 'none'
    });
    resolvedClientId = registration.client_id;
    if (!resolvedClientId) throw new Error('OAuth registration returned no client_id');
    log('registered OAuth client');
  }

  const verifier = crypto.randomBytes(32).toString('base64url');
  const challenge = crypto.createHash('sha256').update(verifier).digest('base64url');
  const state = crypto.randomBytes(12).toString('hex');
  const authorization = {
    response_type: 'code',
    client_id: resolvedClientId,
    redirect_uri: redirectUri,
    code_challenge: challenge,
    code_challenge_method: 'S256',
    state,
    resource: `${base}/mcp`
  };

  // The approval endpoint returns the consent details. A fresh client has no
  // browser session, so the decision below uses a locally-created pairing code.
  const approval = await postJson(`${base}/oauth/mcp/approval`, authorization);
  log(`approval target: ${approval.environmentHost || base}`);

  let redirectTo = approval.redirectTo;
  if (!redirectTo) {
    const pairing = await createPairingCredential(label);
    const decision = await postJson(`${base}/oauth/mcp/decision`, {
      authorization,
      decision: {
        _tag: 'pairing-code',
        access: 'read-only',
        code: pairing.credential
      }
    });
    redirectTo = decision.redirectTo;
  }
  if (!redirectTo) throw new Error('OAuth approval returned no redirect');

  const redirect = new URL(redirectTo);
  if (redirect.searchParams.get('state') !== state) throw new Error('OAuth state mismatch');
  const code = redirect.searchParams.get('code');
  if (!code) throw new Error('OAuth redirect did not include a code');

  const tokenResponse = await fetch(`${base}/oauth/mcp/token`, {
    method: 'POST',
    headers: { 'content-type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({
      grant_type: 'authorization_code',
      code,
      redirect_uri: redirectUri,
      client_id: resolvedClientId,
      code_verifier: verifier,
      resource: `${base}/mcp`
    }),
    signal: AbortSignal.timeout(20_000)
  });
  const tokenText = await tokenResponse.text();
  let token;
  try { token = JSON.parse(tokenText); } catch { token = null; }
  if (!tokenResponse.ok || !token?.access_token) {
    throw new Error(`token exchange failed (${tokenResponse.status}): ${token?.error_description || tokenText.slice(0, 300)}`);
  }
  if (token.token_type !== 'Bearer') throw new Error(`unexpected token type: ${token.token_type}`);
  if (!String(token.scope || '').split(/\s+/).includes('orchestration:read')) {
    throw new Error(`token is missing orchestration:read (scope: ${token.scope})`);
  }

  // Prove the credential works against MCP before writing it to disk.
  const client = new McpClient({ url: mcpUrl, token: token.access_token });
  await client.callTool('t3_environment_read', {});

  return {
    token: token.access_token,
    clientId: resolvedClientId,
    redirectUri,
    expiresIn: Number(token.expires_in) || 0,
    scope: token.scope,
    method: 'oauth'
  };
}

export async function testToken(mcpUrl, token) {
  const client = new McpClient({ url: mcpUrl, token });
  await client.callTool('t3_environment_read', {});
  return true;
}
