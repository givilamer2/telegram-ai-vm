import test from 'node:test';
import assert from 'node:assert/strict';
import { Usage } from '../usage.mjs';

test('external-provider quota requests explain their unsupported limit reporting', async () => {
  const messages = [];
  let clientCalls = 0;
  const usage = new Usage({
    state: { settings: { model: 'ntnu/mistralai/Mistral-Medium-3.5-128B' } },
    save: async () => {},
    send: async text => messages.push(text),
    getClient: async () => { clientCalls++; },
    isBusy: () => false,
  });
  await usage.limits();
  assert.equal(clientCalls, 0);
  assert.match(messages[0], /External provider limits are not exposed/);
});
