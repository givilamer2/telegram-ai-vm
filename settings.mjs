import { randomBytes } from 'node:crypto';

export const SETTINGS_COMMANDS = new Set(['/settings', '/models', '/model']);

/** GitHub Student plans currently expose Copilot Fusion Standard. */
export class Settings {
  actions = new Map();

  constructor({ state, save, send, isBusy, models = [] }) {
    Object.assign(this, { state, save, send, isBusy, models });
  }

  async initialize() {
    const model = this.state.settings?.model;
    if (model === 'fusion' || this.models.some(item => item.id === model)) return;
    this.state.settings = { model: 'fusion', fusionTier: 'standard' };
    await this.save();
  }

  turnParams() {
    const model = this.state.settings?.model || 'fusion';
    return { model, ...(model === 'fusion' && { fusionTier: 'standard' }) };
  }

  button(text, action) {
    const now = Date.now();
    for (const [key, value] of this.actions) if (value.expires <= now) this.actions.delete(key);
    if (this.actions.size >= 200) this.actions.delete(this.actions.keys().next().value);
    const key = randomBytes(8).toString('hex');
    this.actions.set(key, { ...action, expires: now + 15 * 60_000 });
    return { text, callback_data: `setting:${key}` };
  }

  async show() {
    const current = this.state.settings?.model || 'fusion';
    const models = [
      { id: 'fusion', name: 'Copilot Fusion · Standard' },
      ...this.models,
    ];
    await this.send(`Choose a model. Current: ${models.find(model => model.id === current)?.name || current}.\nFusion Standard is available with GitHub Student. Other providers are configured by the bridge administrator.`, {
      reply_markup: { inline_keyboard: [
        ...models.map(model => [this.button(`${model.id === current ? '✓ ' : ''}${model.name}`, { model: model.id })]),
        [{ text: 'Thread permissions', callback_data: 'threads:permissions' }],
      ] },
    });
  }

  async select(model) {
    if (this.isBusy()) {
      await this.send('A task is running. Wait for its reply or send /stop before changing settings.');
      return;
    }
    if (model !== 'fusion' && !this.models.some(item => item.id === model)) {
      await this.send('That model is not configured for this bridge. Open /model to see available choices.');
      return;
    }
    const previous = this.state.settings;
    this.state.settings = { model, ...(model === 'fusion' && { fusionTier: 'standard' }) };
    try { await this.save(); }
    catch (error) { this.state.settings = previous; throw error; }
    await this.send(`Saved model: ${model === 'fusion' ? 'Copilot Fusion Standard' : this.models.find(item => item.id === model)?.name}.`);
  }

  async command(text) {
    const [command, ...words] = text.trim().split(/\s+/);
    if (!SETTINGS_COMMANDS.has(command)) return false;
    if (words.length > 1 || (command === '/models' && words.length)) {
      await this.send('Use /model to view available models, or /settings reset to select Fusion Standard.');
    } else if (words[0] === 'reset') {
      await this.select('fusion');
    } else if (words[0]) {
      const selected = words[0].toLowerCase() === 'standard' ? 'fusion' : words[0];
      await this.select(selected);
    } else {
      await this.show();
    }
    return true;
  }

  async callback(data) {
    if (!data?.startsWith('setting:')) return false;
    const key = data.slice(8);
    const action = this.actions.get(key);
    this.actions.delete(key);
    if (!action || action.expires <= Date.now()) {
      await this.send('This settings button expired. Open /model again.');
      return true;
    }
    if (action.model) await this.select(action.model);
    return true;
  }
}
