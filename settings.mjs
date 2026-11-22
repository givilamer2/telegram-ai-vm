import { randomBytes } from 'node:crypto';

export const SETTINGS_COMMANDS = new Set(['/settings', '/models', '/model', '/effort', '/speed']);

/** Keeps Telegram controls and validation separate from the Codex transport. */
export class Settings {
  actions = new Map();

  constructor({ state, save, send, getClient, isBusy }) {
    Object.assign(this, { state, save, send, getClient, isBusy });
  }

  async initialize(result) {
    if (this.state.settings) return;
    this.state.settings = {
      model: result.model,
      effort: result.reasoningEffort || null,
      speed: result.serviceTier || 'default',
    };
    await this.save();
  }

  /** Explicit per-turn values prevent settings from leaking from earlier turns. */
  turnParams() {
    const selected = this.state.settings;
    if (!selected) return {};
    return { model: selected.model, effort: selected.effort, serviceTierForTurn: selected.speed };
  }

  async catalog() {
    const client = await this.getClient();
    const models = [];
    let cursor;
    do {
      const result = await client.call('model/list', { limit: 100, includeHidden: false, ...(cursor ? { cursor } : {}) });
      models.push(...result.data.filter(model => !model.hidden));
      cursor = result.nextCursor;
    } while (cursor);
    if (!models.length) throw new Error('Codex did not return any selectable models.');
    return models;
  }

  currentModel(models) {
    const selected = this.state.settings;
    const current = models.find(model => model.model === selected?.model || model.id === selected?.model);
    if (!current) throw new Error('The saved model is not in the current catalog. Choose one with /model.');
    return current;
  }

  button(text, action) {
    const now = Date.now();
    for (const [key, value] of this.actions) if (value.expires <= now) this.actions.delete(key);
    // Bound memory even when the owner repeatedly requests new menus.
    if (this.actions.size >= 200) this.actions.delete(this.actions.keys().next().value);
    const key = randomBytes(8).toString('hex');
    this.actions.set(key, { ...action, expires: now + 15 * 60_000 });
    return { text, callback_data: `setting:${key}` };
  }

  async show(menu, models) {
    if (menu === 'model') {
      await this.send(`Choose a model. Current: ${this.state.settings?.model || 'Codex default'}.\nOptions come from your local Codex catalog; account access is checked when you run a task.\nNext, choose the reasoning effort.`, {
        reply_markup: { inline_keyboard: models.map(model => [this.button(model.displayName, { wizardModel: model.model })]) },
      });
      return;
    }
    const model = this.currentModel(models);
    const selected = this.state.settings;
    if (menu === 'effort') {
      const efforts = model.supportedReasoningEfforts;
      await this.send(`Reasoning effort for ${model.displayName}. Current: ${selected.effort || model.defaultReasoningEffort}.\nHigher levels can take longer and use more of your allowance.\n${efforts.map(option => `${option.reasoningEffort}: ${option.description}`).join('\n')}`, {
        reply_markup: { inline_keyboard: efforts.map(option => [this.button(option.reasoningEffort, { field: 'effort', value: option.reasoningEffort, model: model.model })]) },
      });
      return;
    }
    if (menu === 'speed') {
      const tiers = model.serviceTiers || [];
      await this.send(`Speed for ${model.displayName}. Current: ${selected.speed}.\nStandard uses the default service tier.\n${tiers.map(tier => `${tier.name}: ${tier.description}`).join('\n')}`, {
        reply_markup: { inline_keyboard: [
          [this.button('Standard', { field: 'speed', value: 'default', model: model.model })],
          ...tiers.map(tier => [this.button(tier.name, { field: 'speed', value: tier.id, model: model.model })]),
        ] },
      });
      return;
    }
    await this.send(`Model: ${model.displayName} (${model.model})\nReasoning effort: ${selected.effort || model.defaultReasoningEffort}\nSpeed: ${selected.speed}\n\nThese settings apply to new tasks and survive restarts and /new.`, {
      reply_markup: { inline_keyboard: [
        [this.button('Model', { menu: 'model' }), this.button('Reasoning effort', { menu: 'effort' }), this.button('Speed', { menu: 'speed' })],
        [this.button('Restore default settings', { field: 'model', value: 'default' })],
        [{ text: 'Thread permissions', callback_data: 'threads:permissions' }],
      ] },
    });
  }

  async change(field, value, models, expectedModel) {
    if (this.isBusy()) { await this.send('A task is running. Wait for its reply or send /stop before changing settings.'); return; }
    let next;
    if (field === 'model') {
      const model = value === 'default'
        ? models.find(model => model.isDefault) || models[0]
        : models.find(model => model.model === value || model.id === value);
      if (!model) { await this.send('Unknown model. Use /model to choose from the current catalog.'); return; }
      next = { model: model.model, effort: model.defaultReasoningEffort, speed: model.defaultServiceTier || 'default' };
    } else {
      const model = this.currentModel(models);
      if (expectedModel && expectedModel !== model.model) { await this.send('The model changed since this menu was opened. Open /model again.'); return; }
      next = { ...this.state.settings };
      if (field === 'effort') {
        const effort = value === 'default' ? model.defaultReasoningEffort : value;
        if (!model.supportedReasoningEfforts.some(option => option.reasoningEffort === effort)) {
          await this.send(`Unsupported effort. Choose: ${model.supportedReasoningEfforts.map(option => option.reasoningEffort).join(', ')}.`); return;
        }
        next.effort = effort;
      } else if (field === 'speed') {
        const tiers = model.serviceTiers || [];
        const tier = tiers.find(tier => tier.id === value || tier.name.toLowerCase() === value);
        if (['standard', 'default'].includes(value)) next.speed = 'default';
        else if (tier) next.speed = tier.id;
        else { await this.send('Unsupported speed for this model. Use /speed to see its options.'); return; }
      } else { throw new Error('Unknown setting.'); }
    }
    const previous = this.state.settings;
    this.state.settings = next;
    try { await this.save(); }
    catch (error) { this.state.settings = previous; throw error; }
    await this.send(`Saved settings.\nModel: ${next.model}\nReasoning effort: ${next.effort || 'default'}\nSpeed: ${next.speed}`);
  }

  /** Called only after the bridge has verified the Telegram account. */
  async command(text) {
    const [command, ...words] = text.trim().split(/\s+/);
    if (!SETTINGS_COMMANDS.has(command)) return false;
    try {
      const models = await this.catalog();
      if (words.length > 1 || (command === '/models' && words.length)) {
        await this.send('Use /model <model-id>, /effort <level>, /speed <tier>, or /settings reset.');
      } else if (command === '/settings' && words[0]) {
        if (words[0] === 'reset') await this.change('model', 'default', models);
        else await this.send('Use /settings to open controls, or /settings reset for the catalog defaults.');
      } else if (words[0]) {
        await this.change(command.slice(1), words[0], models);
      } else {
        await this.show(command === '/models' ? 'model' : command.slice(1), models);
      }
    } catch { await this.send('Could not load or save Codex settings. Check the local Codex connection and try /model again.'); }
    return true;
  }

  async callback(data) {
    if (!data?.startsWith('setting:')) return false;
    const key = data.slice(8);
    const action = this.actions.get(key);
    this.actions.delete(key);
    if (!action || action.expires <= Date.now()) { await this.send('This settings button expired. Open /model again.'); return true; }
    try {
      const models = await this.catalog();
      if (action.wizardModel) {
        const model = models.find(item => item.model === action.wizardModel);
        if (!model) { await this.send('That model is no longer available. Open /model again.'); return true; }
        await this.send(`Choose reasoning effort for ${model.displayName}.\n${model.supportedReasoningEfforts.map(option => `${option.reasoningEffort}: ${option.description}`).join('\n')}`, { reply_markup: { inline_keyboard: model.supportedReasoningEfforts.map(option => [this.button(option.reasoningEffort, { wizardSave: model.model, effort: option.reasoningEffort })]) } });
      } else if (action.wizardSave) {
        if (this.isBusy()) { await this.send('Wait for the current task to finish before changing the model.'); return true; }
        const model = models.find(item => item.model === action.wizardSave);
        if (!model?.supportedReasoningEfforts.some(option => option.reasoningEffort === action.effort)) { await this.send('This option is no longer available. Open /model again.'); return true; }
        const previous = this.state.settings;
        this.state.settings = { model: model.model, effort: action.effort, speed: model.defaultServiceTier || 'default' };
        try { await this.save(); } catch (error) { this.state.settings = previous; throw error; }
        await this.send(`Saved settings.\nModel: ${model.displayName}\nReasoning effort: ${action.effort}`);
      } else if (action.menu) await this.show(action.menu, models);
      else await this.change(action.field, action.value, models, action.model);
    } catch { await this.send('Could not update settings. Open /settings and try again.'); }
    return true;
  }
}
