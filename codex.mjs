import { spawn, execFile } from 'node:child_process';
import { createInterface } from 'node:readline';
import { EventEmitter } from 'node:events';
import { promisify } from 'node:util';
import { access } from 'node:fs/promises';
import { join } from 'node:path';

/** Resolve the installed desktop package each launch; its versioned path changes on update. */
export async function resolveCodexExecutable(config) {
  if (config.codexSource === 'desktop') {
    const { stdout } = await promisify(execFile)('powershell.exe', [
      '-NoProfile', '-NonInteractive', '-Command',
      "Get-AppxPackage -Name 'OpenAI.Codex' | Sort-Object -Property Version -Descending | Select-Object -First 1 -ExpandProperty InstallLocation",
    ], { windowsHide: true, timeout: 10_000 });
    const location = stdout.trim();
    if (!location) throw new Error('The Codex desktop app is not installed for this Windows account.');
    const executable = join(location, 'app', 'resources', 'codex.exe');
    await access(executable);
    return executable;
  }
  if (!config.codexPath) throw new Error('Set codexSource to desktop or configure codexPath.');
  await access(config.codexPath);
  return config.codexPath;
}

/** A local, stdio-only connection to the official Codex app server. */
export class Codex extends EventEmitter {
  pending = new Map();
  sequence = 0;

  constructor(executable, cwd) {
    super();
    this.child = spawn(executable, [
      '--disable', 'multi_agent', '--disable', 'multi_agent_v2', '--enable', 'default_mode_request_user_input',
      'app-server', '--listen', 'stdio://',
    ], {
      cwd, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'],
    });
    createInterface({ input: this.child.stdout }).on('line', line => {
      let message;
      try { message = JSON.parse(line); } catch { return; }
      if (message.method) {
        this.emit(message.id === undefined ? 'notification' : 'request', message);
      } else {
        const pending = this.pending.get(message.id);
        if (!pending) return;
        clearTimeout(pending.timeout);
        this.pending.delete(message.id);
        if (message.error) pending.reject(new Error(message.error.message));
        else pending.resolve(message.result);
      }
    });
    // Keep credentials and raw provider errors out of Telegram and log files.
    this.child.stderr.resume();
    this.child.on('error', error => this.fail(error));
    this.child.on('exit', () => this.fail(new Error('Codex process exited. Restart the bridge.')));
  }

  fail(error) {
    for (const pending of this.pending.values()) {
      clearTimeout(pending.timeout);
      pending.reject(error);
    }
    this.pending.clear();
    this.emit('disconnected');
  }

  write(message) {
    if (this.child.stdin.destroyed) throw new Error('Codex is disconnected.');
    this.child.stdin.write(JSON.stringify(message) + '\n');
  }

  call(method, params = {}) {
    const id = ++this.sequence;
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`Codex request timed out: ${method}`));
      }, 60_000);
      this.pending.set(id, { resolve, reject, timeout });
      try { this.write({ id, method, params }); }
      catch (error) { clearTimeout(timeout); this.pending.delete(id); reject(error); }
    });
  }

  async initialize() {
    await this.call('initialize', {
      clientInfo: { name: 'personal_telegram_bridge', title: 'Personal Telegram Bridge', version: '1.0.0' },
      capabilities: { experimentalApi: true },
    });
    this.write({ method: 'initialized' });
  }

  reply(id, result) { this.write({ id, result }); }
  reject(id) { this.write({ id, error: { code: -32601, message: 'This interaction is not supported by the Telegram bridge.' } }); }
  close() { this.child.stdin.end(); this.child.kill(); }
}
