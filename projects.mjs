import { execFile } from 'node:child_process';
import { readdir, realpath, stat } from 'node:fs/promises';
import { basename, isAbsolute, join, relative, resolve } from 'node:path';
import { promisify } from 'node:util';

const execute = promisify(execFile);
const maxProjects = 40;
const maxBranches = 40;

export function projectRoot(config) {
  return resolve(config.projectRoot || config.workspace || '.');
}

function inside(root, path) {
  const child = relative(root, path);
  return child === '' || (!isAbsolute(child) && !/^\.\.(?:[\\/]|$)/.test(child));
}

async function git(directory, args) {
  const { stdout } = await execute('git', ['-C', directory, ...args], {
    windowsHide: true, timeout: 15_000, maxBuffer: 1024 * 1024,
  });
  return stdout.trim();
}

export async function listProjects(config) {
  const root = await realpath(projectRoot(config));
  const entries = await readdir(root, { withFileTypes: true });
  const projects = [];
  for (const entry of entries) {
    if (!entry.isDirectory() || entry.name.startsWith('.')) continue;
    const path = join(root, entry.name);
    try {
      const resolved = await realpath(path);
      if (!inside(root, resolved)) continue;
      const marker = await stat(join(resolved, '.git'));
      if (!marker.isDirectory() && !marker.isFile()) continue;
      projects.push({ name: entry.name, path: resolved });
    } catch {
      // Not a Git project, or a link outside the project root.
    }
    if (projects.length >= maxProjects) break;
  }
  return projects.sort((a, b) => a.name.localeCompare(b.name));
}

export async function projectBranches(path) {
  const local = (await git(path, ['for-each-ref', '--format=%(refname:short)', 'refs/heads']))
    .split('\n').filter(Boolean);
  let remote = [];
  try {
    remote = (await git(path, ['for-each-ref', '--format=%(refname:short)', 'refs/remotes']))
      .split('\n').filter(name => name && !name.endsWith('/HEAD'))
      .map(name => name.replace(/^[^/]+\//, ''))
      .filter(name => !local.includes(name));
  } catch {
    // A repository without remotes still has local branches.
  }
  return [...new Set([...local, ...remote])].sort().slice(0, maxBranches);
}

export async function currentBranch(path) {
  try { return await git(path, ['branch', '--show-current']); }
  catch { return ''; }
}

function checkoutError(error) {
  const detail = `${error.stderr || ''}${error.stdout || ''}${error.message || ''}`;
  if (/would be overwritten|local changes|Please commit your changes or stash/i.test(detail)) {
    return new Error('This project has uncommitted changes that conflict with that branch. Commit or stash them first.');
  }
  return error;
}

export async function checkoutBranch(path, branch) {
  const branches = await projectBranches(path);
  if (!branches.includes(branch)) throw new Error('That branch is not available in this project.');
  if (await currentBranch(path) === branch) return branch;
  const local = (await git(path, ['for-each-ref', '--format=%(refname:short)', 'refs/heads']))
    .split('\n').filter(Boolean);
  try {
    if (local.includes(branch)) {
      await git(path, ['checkout', branch]);
    } else {
      const remotes = (await git(path, ['for-each-ref', '--format=%(refname:short)', 'refs/remotes']))
        .split('\n').filter(name => name.endsWith(`/${branch}`));
      if (!remotes.length) throw new Error('That remote branch is no longer available.');
      await git(path, ['checkout', '-b', branch, '--track', remotes[0]]);
    }
  } catch (error) {
    throw checkoutError(error);
  }
  return branch;
}

export async function createBranch(path, name) {
  if (!/^[\w][\w./-]{0,99}$/.test(name) || name.endsWith('/') || name.includes('..')) {
    throw new Error('Use a valid Git branch name.');
  }
  const existing = await projectBranches(path);
  if (existing.includes(name)) throw new Error('That branch already exists.');
  try {
    await git(path, ['checkout', '-b', name]);
  } catch (error) {
    throw checkoutError(error);
  }
  return name;
}

export async function projectRepository(path) {
  try {
    const url = await git(path, ['remote', 'get-url', 'origin']);
    const match = url.match(/github\.com[:/]([\w.-]+\/[\w.-]+?)(?:\.git)?$/i);
    return match?.[1] || '';
  } catch {
    return '';
  }
}

export async function listGitHubRepos() {
  const { stdout } = await execute('gh', ['repo', 'list', '--limit', '50', '--json', 'nameWithOwner,description,isPrivate'], {
    windowsHide: true, timeout: 30_000, maxBuffer: 1024 * 1024,
  });
  return JSON.parse(stdout).map(repo => ({
    name: repo.nameWithOwner,
    description: repo.description || '',
    private: Boolean(repo.isPrivate),
  }));
}

export async function cloneRepository(repo, root) {
  if (!/^[\w.-]+\/[\w.-]+$/.test(repo)) throw new Error('Repository must be in owner/repo format.');
  const name = repo.split('/')[1];
  const path = join(root, name);
  await execute('gh', ['repo', 'clone', repo, path], {
    windowsHide: true, timeout: 300_000, maxBuffer: 1024 * 1024,
  });
  return path;
}

export function projectName(path) {
  return basename(path);
}
