import crypto from 'node:crypto';

export function safeEqual(a, b) {
  const left = Buffer.from(String(a ?? ''), 'utf8');
  const right = Buffer.from(String(b ?? ''), 'utf8');
  if (left.length !== right.length) return false;
  return crypto.timingSafeEqual(left, right);
}

export function parseCookies(header) {
  const cookies = {};
  if (!header) return cookies;
  for (const part of String(header).split(';')) {
    const index = part.indexOf('=');
    if (index < 0) continue;
    const name = part.slice(0, index).trim();
    if (!name) continue;
    try { cookies[name] = decodeURIComponent(part.slice(index + 1).trim()); } catch { cookies[name] = part.slice(index + 1).trim(); }
  }
  return cookies;
}

export function extractToken(req, url) {
  const authorization = req.headers.authorization || '';
  if (authorization.startsWith('Bearer ')) return authorization.slice(7).trim();
  const queryToken = url.searchParams.get('token');
  if (queryToken) return queryToken;
  const cookies = parseCookies(req.headers.cookie);
  if (cookies.display_token) return cookies.display_token;
  const match = url.pathname.match(/^\/d\/([^/]+)/);
  if (match) {
    try { return decodeURIComponent(match[1]); } catch { return match[1]; }
  }
  return '';
}

export function verifyTelegramInitData(initData, botToken, ownerId, maxAgeSeconds = 86_400) {
  if (!initData || !botToken) return false;
  let params;
  try { params = new URLSearchParams(initData); } catch { return false; }
  const hash = params.get('hash');
  if (!hash) return false;
  params.delete('hash');
  const dataCheckString = [...params.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([key, value]) => `${key}=${value}`)
    .join('\n');
  const secret = crypto.createHmac('sha256', 'WebAppData').update(botToken).digest();
  const expected = crypto.createHmac('sha256', secret).update(dataCheckString).digest('hex');
  if (!safeEqual(hash, expected)) return false;

  const authDate = Number(params.get('auth_date'));
  if (!Number.isFinite(authDate) || authDate <= 0) return false;
  if (Date.now() - authDate * 1000 > maxAgeSeconds * 1000) return false;

  if (ownerId) {
    let user;
    try { user = JSON.parse(params.get('user') || '{}'); } catch { return false; }
    if (String(user.id) !== String(ownerId)) return false;
  }
  return true;
}

export function isAuthorized({ req, url, displayToken, telegramBotToken, ownerId }) {
  if (displayToken && safeEqual(extractToken(req, url), displayToken)) return true;
  const initData = req.headers['x-telegram-init-data'];
  // Require an explicit owner id: a bot token alone must not turn on
  // tokenless access for every Telegram user.
  return Boolean(telegramBotToken && ownerId && verifyTelegramInitData(initData, telegramBotToken, ownerId));
}
