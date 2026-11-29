const numeric = value => typeof value === 'number' && Number.isFinite(value);
const number = value => numeric(value) ? value.toLocaleString('en-US') : 'unavailable';

export function duration(ms) {
  if (!numeric(ms) || ms < 0) return 'unavailable';
  const seconds = Math.round(ms / 1000);
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

function measuredUsage(calls = []) {
  const sum = field => calls.reduce((total, call) => total + (numeric(call[field]) ? call[field] : 0), 0);
  const hasTokens = calls.some(call => numeric(call.inputTokens) || numeric(call.outputTokens));
  const creditCalls = calls.filter(call => call.aiCreditsStatus === 'complete' && numeric(call.copilotUsage?.totalNanoAiu));
  const totalNanoAiu = creditCalls.reduce((total, call) => total + call.copilotUsage.totalNanoAiu, 0);
  return {
    ...(hasTokens && {
      tokens: {
        inputTokens: sum('inputTokens'),
        cachedInputTokens: sum('cacheReadTokens'),
        outputTokens: sum('outputTokens'),
        reasoningOutputTokens: sum('reasoningTokens'),
        totalTokens: sum('inputTokens') + sum('outputTokens'),
      },
    }),
    ...(calls.length && creditCalls.length === calls.length && { totalNanoAiu }),
  };
}

function formatCredits(totalNanoAiu) {
  return `${(totalNanoAiu / 1_000_000_000).toLocaleString('en-US', { maximumFractionDigits: 3 })} AI credits`;
}

export function formatReport(report) {
  const lines = [`Prompt usage (${report.status})`, `Elapsed: ${duration(report.durationMs)} (includes tools and approval waits)`];
  if (report.model) lines.push(`Model: ${report.model}`);
  const isFusion = report.model === 'fusion';
  lines.push(report.totalNanoAiu !== undefined
    ? `AI credits used: ${formatCredits(report.totalNanoAiu)}.`
    : isFusion
      ? 'Copilot AI credits: unavailable for this prompt.'
      : 'Provider cost or credits: not reported by this bridge.');
  const tokens = report.tokens;
  if (tokens) {
    lines.push(
      `Tokens: ${number(tokens.totalTokens)} total`,
      `Input: ${number(tokens.inputTokens)}; cached input: ${number(tokens.cachedInputTokens)}`,
      `Output: ${number(tokens.outputTokens)}; reasoning: ${number(tokens.reasoningOutputTokens)}`,
    );
    lines.push('Cached input is included in input; reasoning is included in output.');
  } else {
    lines.push('Tokens: unavailable for this prompt.');
  }
  lines.push(isFusion
    ? 'AI credits are Copilot-reported usage units, not a currency estimate.'
    : 'Token counts are provider-reported when available; billing is provider-specific.');
  return lines.join('\n');
}

function quotaLines(result, timeZone) {
  const snapshots = result?.quotaSnapshots;
  if (!snapshots || !Object.keys(snapshots).length) return ['Quota information is unavailable for this account.'];
  return Object.entries(snapshots).map(([name, snapshot]) => {
    const label = name.replaceAll('_', ' ');
    if (snapshot.isUnlimitedEntitlement) return `${label}: unlimited entitlement.`;
    const remaining = numeric(snapshot.remainingPercentage)
      ? `${snapshot.remainingPercentage.toLocaleString('en-US', { maximumFractionDigits: 1 })}% remaining`
      : 'remaining amount unavailable';
    const used = numeric(snapshot.usedRequests) && numeric(snapshot.entitlementRequests)
      ? `${number(snapshot.usedRequests)} of ${number(snapshot.entitlementRequests)} requests used`
      : 'request count unavailable';
    let reset = '';
    if (snapshot.resetDate) {
      const date = new Date(snapshot.resetDate);
      if (!Number.isNaN(date.valueOf())) {
        reset = `; resets ${new Intl.DateTimeFormat('en-GB', {
          timeZone, dateStyle: 'medium', timeStyle: 'short',
        }).format(date)}`;
      }
    }
    return `${label}: ${remaining}; ${used}${reset}.`;
  });
}

export class Usage {
  current = null;

  constructor({ state, save, send, getClient, isBusy, timeZone = 'Europe/Berlin', now = Date.now }) {
    Object.assign(this, { state, save, send, getClient, isBusy, timeZone, now });
    state.usageReports ??= true;
  }

  async limits() {
    if (this.state.settings?.model !== 'fusion') {
      await this.send('Copilot account quotas are available only with Fusion selected. External provider limits are not exposed by this bridge.');
      return;
    }
    let result;
    try { result = await (await this.getClient()).call('account.getQuota'); }
    catch (error) {
      if (!/Sign in to GitHub Copilot/.test(error.message)) throw error;
      await this.send('Sign in to GitHub Copilot for this service account before checking account quotas.');
      return;
    }
    await this.send(['Copilot account quotas', ...quotaLines(result, this.timeZone), `Times: ${this.timeZone}.`].join('\n'), {
      reply_markup: { inline_keyboard: [[{ text: 'Refresh quotas', callback_data: 'usage:limits' }]] },
    });
  }

  async menu() {
    await this.send(`After-prompt usage summaries: ${this.state.usageReports ? 'ON' : 'OFF'}.\nIncludes Copilot-reported AI credits, tokens, and elapsed time.${this.state.lastUsage ? '\n\n' + formatReport(this.state.lastUsage) : '\nNo prompt measured yet.'}`, {
      reply_markup: { inline_keyboard: [[
        { text: this.state.usageReports ? 'Turn summaries off' : 'Turn summaries on', callback_data: `usage:reports:${this.state.usageReports ? 'off' : 'on'}` },
        { text: 'Account quotas', callback_data: 'usage:limits' },
      ]] },
    });
  }

  async toggle(enabled) {
    const previous = this.state.usageReports;
    this.state.usageReports = enabled;
    try { await this.save(); }
    catch (error) { this.state.usageReports = previous; throw error; }
    await this.send(`After-prompt usage summaries ${enabled ? 'ON' : 'OFF'}. Saved across restarts.`);
  }

  async begin(threadId, startedMs = this.now(), model = 'fusion') {
    this.current = { threadId, startedMs, model, calls: [] };
  }

  liveQuota() {
    const usage = measuredUsage(this.current?.calls);
    if (usage.totalNanoAiu !== undefined) return [`${formatCredits(usage.totalNanoAiu)} used so far`];
    if (usage.tokens) return [`${number(usage.tokens.totalTokens)} tokens reported so far`];
    return [this.current?.model === 'fusion' ? 'AI credits unavailable so far' : 'Provider usage unavailable so far'];
  }

  currentTaskQuota() {
    const usage = measuredUsage(this.current?.calls);
    if (usage.totalNanoAiu !== undefined) return formatCredits(usage.totalNanoAiu);
    if (usage.tokens) return `${number(usage.tokens.totalTokens)} tokens`;
    return this.current?.model === 'fusion' ? 'AI credits unavailable' : 'Provider usage unavailable';
  }

  currentTokens() {
    return measuredUsage(this.current?.calls).tokens;
  }

  event(event) {
    if (event?.type === 'assistant.usage' && this.current) this.current.calls.push(event.data);
  }

  async finish({ status, model }, { notify = true } = {}) {
    const run = this.current;
    if (!run) return;
    this.current = null;
    const measured = measuredUsage(run.calls);
    const report = {
      status,
      durationMs: this.now() - run.startedMs,
      ...(model && { model }),
      ...(measured.tokens && { tokens: measured.tokens }),
      ...(measured.totalNanoAiu !== undefined && { totalNanoAiu: measured.totalNanoAiu }),
    };
    this.state.lastUsage = report;
    await this.save();
    if (notify && this.state.usageReports) await this.send(formatReport(report));
    return report;
  }

  cancelMeasurement() { this.current = null; }

  async command(text) {
    const [command, ...args] = text.trim().split(/\s+/);
    if (!['/limits', '/quota', '/usage', '/stats'].includes(command)) return false;
    if (['/usage', '/stats'].includes(command)) {
      if (!args.length) await this.menu();
      else if (args.length === 1 && ['on', 'off'].includes(args[0])) await this.toggle(args[0] === 'on');
      else await this.send('Use /usage, /usage on or /usage off.');
    } else if (args.length) {
      await this.send(`Use ${command} without arguments.`);
    } else {
      await this.limits();
    }
    return true;
  }

  async callback(data) {
    if (!data?.startsWith('usage:')) return false;
    const [, action, value] = data.split(':');
    if (action === 'menu') await this.menu();
    else if (action === 'limits') await this.limits();
    else if (action === 'reports' && ['on', 'off'].includes(value)) await this.toggle(value === 'on');
    return true;
  }
}
