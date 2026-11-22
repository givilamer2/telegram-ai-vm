import { randomBytes } from 'node:crypto';

export const MODES = {
  auto: { label: 'Auto-Review', sandbox: 'workspace-write', approvalPolicy: 'on-request', approvalsReviewer: 'auto_review', effectiveSandbox: 'workspaceWrite' },
  ask: { label: 'Ask me', sandbox: 'workspace-write', approvalPolicy: 'on-request', approvalsReviewer: 'user', effectiveSandbox: 'workspaceWrite' },
  full: { label: 'Full access', sandbox: 'danger-full-access', approvalPolicy: 'never', approvalsReviewer: 'user', effectiveSandbox: 'dangerFullAccess' },
};
export function permissionFor(state, threadId = state.threadId) {
  return (threadId ? state.threadPermissions?.[threadId] : state.pendingPermission) || state.defaultPermission || 'auto';
}

export function applyPermissionDefault(state, config) {
  state.defaultPermission = Object.hasOwn(MODES, config.defaultPermission) ? config.defaultPermission : 'auto';
  if (!config.permissionRevision || state.permissionRevision === config.permissionRevision) return;
  state.permissionRevision = config.permissionRevision;
  delete state.pendingPermission;
  if (state.threadId) state.threadPermissions = { ...state.threadPermissions, [state.threadId]: state.defaultPermission };
}
export function modeParams(mode) {
  const { sandbox, approvalPolicy, approvalsReviewer } = MODES[mode] || MODES.auto;
  return { sandbox, approvalPolicy, approvalsReviewer };
}
export function verifyMode(result, mode) {
  const selected = MODES[mode] || MODES.auto;
  if (result.approvalPolicy !== selected.approvalPolicy || result.approvalsReviewer !== selected.approvalsReviewer || result.sandbox?.type !== selected.effectiveSandbox) throw new Error('Requested permissions were not applied.');
}
export class Threads {
  actions = new Map();
  constructor({ state, send, getClient, isBusy, select, setMode, workspace }) { Object.assign(this, { state, send, getClient, isBusy, select, setMode, workspace }); }
  button(text, action) {
    const now = Date.now();
    for (const [key, item] of this.actions) if (item.expires <= now) this.actions.delete(key);
    if (this.actions.size >= 200) this.actions.delete(this.actions.keys().next().value);
    const key = randomBytes(8).toString('hex');
    this.actions.set(key, { ...action, expires: now + 900000 });
    return { text, callback_data: `thread:${key}` };
  }
  mode() { return permissionFor(this.state); }
  async list(cursor) {
    const client = await this.getClient();
    const page = await client.call('thread/list', { limit: 8, cwd: this.workspace, currentAccountOnly: true, sourceKinds: ['cli', 'vscode', 'appServer'], sortKey: 'updated_at', ...(cursor ? { cursor } : {}) });
    const rows = page.data.map(thread => [this.button(`${thread.id === this.state.threadId ? '✓ ' : ''}${(thread.name || thread.preview || 'Untitled').replace(/\s+/g, ' ').slice(0, 48)}`, { select: thread.id })]);
    if (page.nextCursor) rows.push([this.button('More threads', { cursor: page.nextCursor })]);
    rows.push([{ text: 'Permissions for current thread', callback_data: 'threads:permissions' }]);
    await this.send(`Threads for this project. Current permissions: ${MODES[this.mode()].label}. Select a thread to continue it.${page.data.length ? '' : '\nNo saved threads found.'}`, { reply_markup: { inline_keyboard: rows } });
  }
  async permissions() {
    const id = this.state.threadId || null;
    await this.send(`Permissions for ${id ? 'this thread' : 'the new conversation'}: ${MODES[this.mode()].label}.\nAuto-Review uses workspace access and automatically reviews approval requests. Ask me sends approval buttons. Full access runs without sandbox restrictions or approvals, with your Windows account's permissions.`, { reply_markup: { inline_keyboard: Object.entries(MODES).map(([value, mode]) => [this.button(`${value === this.mode() ? '✓ ' : ''}${mode.label}`, { mode: value, threadId: id })]) } });
  }
  async callback(data) {
    if (data === 'threads:list') { try { await this.list(); } catch { await this.send('Could not list threads. Check the Codex connection.'); } return true; }
    if (data === 'threads:permissions') { await this.permissions(); return true; }
    if (!data?.startsWith('thread:')) return false;
    const key = data.slice(7), action = this.actions.get(key);
    this.actions.delete(key);
    if (!action || action.expires <= Date.now()) { await this.send('This thread menu expired. Open /permission again.'); return true; }
    if (action.cursor) { try { await this.list(action.cursor); } catch { await this.send('Could not list threads.'); } return true; }
    if (this.isBusy()) { await this.send('Wait for the current task to finish or stop it before changing threads or permissions.'); return true; }
    try {
      if (action.select) await this.select(action.select);
      else if (action.mode && action.threadId === this.state.threadId && MODES[action.mode]) await this.setMode(action.mode);
      else await this.send('The selected thread changed. Open its permissions again.');
    } catch (error) {
      if (/no rollout found/i.test(error.message)) await this.send('This thread has no saved conversation to resume. Use /new and then /permission to choose permissions before sending a task.');
      else await this.send('Could not apply the permission change. The previous thread and permissions remain selected. Check your account or local permission restrictions.');
    }
    return true;
  }
}
