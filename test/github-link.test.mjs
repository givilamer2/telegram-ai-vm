import test from 'node:test';
import assert from 'node:assert/strict';
import { copilotLaunchUrl } from '../github-link.mjs';

test('creates an official Copilot app draft link with the prompt prefilled', () => {
  const prompt = 'Fix the failing tests: check é & preserve line breaks\nthen update docs.';
  const url = new URL(copilotLaunchUrl(prompt));
  const appLink = new URL(url.searchParams.get('open'));

  assert.equal(url.origin, 'https://github.com');
  assert.equal(url.pathname, '/copilot/app/launch');
  assert.equal(appLink.protocol, 'ghapp:');
  assert.equal(appLink.hostname, 'session');
  assert.equal(appLink.pathname, '/new');
  assert.equal(appLink.searchParams.get('prompt'), prompt);
});

test('creates a blank Copilot session link without putting content in its URL', () => {
  const url = new URL(copilotLaunchUrl());
  const appLink = new URL(url.searchParams.get('open'));

  assert.equal(appLink.href, 'ghapp://session/new');
});

test('rejects empty or oversized prompts rather than returning a broken Telegram button', () => {
  assert.throws(() => copilotLaunchUrl('  '), TypeError);
  assert.throws(() => copilotLaunchUrl('x'.repeat(2_048)), RangeError);
});
