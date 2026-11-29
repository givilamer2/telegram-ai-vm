import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { copilotLaunchUrl } from '../github-link.mjs';
import { checkoutBranch, createBranch, currentBranch, listProjects, projectBranches } from '../projects.mjs';

const execute = promisify(execFile);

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

test('prefills the repository and branch for a project link', () => {
  const url = new URL(copilotLaunchUrl(undefined, { repo: 'givilamer2/telegram-ai-vm', branch: 'github-cloud-bridge' }));
  const appLink = new URL(url.searchParams.get('open'));

  assert.equal(appLink.hostname, 'session');
  assert.equal(appLink.pathname, '/new/givilamer2/telegram-ai-vm');
  assert.equal(appLink.searchParams.get('branch'), 'github-cloud-bridge');
});

test('rejects invalid repository and branch values', () => {
  assert.throws(() => copilotLaunchUrl(undefined, { repo: 'not-a-repo' }), TypeError);
  assert.throws(() => copilotLaunchUrl(undefined, { branch: 'main' }), TypeError);
  assert.throws(() => copilotLaunchUrl(undefined, { repo: 'owner/repo', branch: ' ' }), TypeError);
});

test('rejects empty or oversized prompts rather than returning a broken Telegram button', () => {
  assert.throws(() => copilotLaunchUrl('  '), TypeError);
  assert.throws(() => copilotLaunchUrl('x'.repeat(2_048)), RangeError);
});

test('lists Git projects and switches branches inside the project root', async t => {
  const root = await mkdtemp(join(tmpdir(), 'telegram-projects-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const project = join(root, 'demo');
  await mkdir(project);
  await execute('git', ['init', '-q', '-b', 'main', project]);
  await execute('git', ['-C', project, 'config', 'user.email', 'test@example.invalid']);
  await execute('git', ['-C', project, 'config', 'user.name', 'Test']);
  await writeFile(join(project, 'README.md'), 'demo\n');
  await execute('git', ['-C', project, 'add', 'README.md']);
  await execute('git', ['-C', project, 'commit', '-q', '-m', 'Initial']);
  await execute('git', ['-C', project, 'branch', 'feature']);

  assert.deepEqual((await listProjects({ projectRoot: root })).map(item => item.name), ['demo']);
  assert.equal(await currentBranch(project), 'main');
  assert.deepEqual(await projectBranches(project), ['feature', 'main']);
  await checkoutBranch(project, 'feature');
  assert.equal(await currentBranch(project), 'feature');
  await assert.rejects(checkoutBranch(project, 'missing'));
});

test('refuses to switch branches over conflicting uncommitted work', async t => {
  const root = await mkdtemp(join(tmpdir(), 'telegram-dirty-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const project = join(root, 'demo');
  await mkdir(project);
  await execute('git', ['init', '-q', '-b', 'main', project]);
  await execute('git', ['-C', project, 'config', 'user.email', 'test@example.invalid']);
  await execute('git', ['-C', project, 'config', 'user.name', 'Test']);
  await writeFile(join(project, 'README.md'), 'demo\n');
  await execute('git', ['-C', project, 'add', 'README.md']);
  await execute('git', ['-C', project, 'commit', '-q', '-m', 'Initial']);
  await execute('git', ['-C', project, 'checkout', '-q', '-b', 'feature']);
  await writeFile(join(project, 'README.md'), 'feature\n');
  await execute('git', ['-C', project, 'commit', '-q', '-am', 'Feature']);
  await execute('git', ['-C', project, 'checkout', '-q', 'main']);
  await writeFile(join(project, 'README.md'), 'edited\n');

  await assert.rejects(checkoutBranch(project, 'feature'), /uncommitted changes/);
  assert.equal(await currentBranch(project), 'main');
  assert.equal(await readFile(join(project, 'README.md'), 'utf8'), 'edited\n');
});
