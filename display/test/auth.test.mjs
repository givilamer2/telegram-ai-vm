import test from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { isAuthorized, parseCookies, safeEqual, verifyTelegramInitData } from '../lib/auth.mjs';

const BOT_TOKEN = '123456:test-token-not-real';

function initData({ botToken = BOT_TOKEN, userId = 42, authDate = Math.floor(Date.now() / 1000), extra = {} } = {}) {
  const params = new URLSearchParams({
    auth_date: String(authDate),
    query_id: 'AAH-test',
    user: JSON.stringify({ id: userId, first_name: 'Test', username: 'test' }),
    ...extra
  });
  const check = [...params.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([key, value]) => `${key}=${value}`).join('\n');
  const secret = crypto.createHmac('sha256', 'WebAppData').update(botToken).digest();
  params.set('hash', crypto.createHmac('sha256', secret).update(check).digest('hex'));
  return params.toString();
}

test('safeEqual compares equal and different values', () => {
  assert.equal(safeEqual('abc', 'abc'), true);
  assert.equal(safeEqual('abc', 'abd'), false);
  assert.equal(safeEqual('abc', 'abcd'), false);
  assert.equal(safeEqual('', ''), true);
});

test('parseCookies handles multiple cookies and malformed parts', () => {
  assert.deepEqual(parseCookies('a=1; b=two; broken; c=%E2%9C%93'), { a: '1', b: 'two', c: '✓' });
  assert.deepEqual(parseCookies(undefined), {});
});

test('Telegram initData validates hash, age, and owner', () => {
  const data = initData();
  assert.equal(verifyTelegramInitData(data, BOT_TOKEN, '42'), true);
  assert.equal(verifyTelegramInitData(data, BOT_TOKEN, '99'), false);
  assert.equal(verifyTelegramInitData(data, 'wrong-token', '42'), false);
  assert.equal(verifyTelegramInitData('', BOT_TOKEN, '42'), false);
});

test('isAuthorized does not enable initData without an owner id', () => {
  const data = initData();
  const req = { headers: { 'x-telegram-init-data': data } };
  const url = new URL('http://127.0.0.1/api/snapshot');
  assert.equal(isAuthorized({ req, url, displayToken: '', telegramBotToken: BOT_TOKEN, ownerId: '' }), false);
  assert.equal(isAuthorized({ req, url, displayToken: '', telegramBotToken: BOT_TOKEN, ownerId: '42' }), true);
  assert.equal(isAuthorized({ req, url, displayToken: '', telegramBotToken: BOT_TOKEN, ownerId: '99' }), false);
});

test('Telegram initData rejects expired and tampered data', () => {
  const old = initData({ authDate: Math.floor(Date.now() / 1000) - 90_000 });
  assert.equal(verifyTelegramInitData(old, BOT_TOKEN, '42'), false);

  const params = new URLSearchParams(initData());
  params.set('user', JSON.stringify({ id: 42, first_name: 'Evil' }));
  assert.equal(verifyTelegramInitData(params.toString(), BOT_TOKEN, '42'), false);
});
