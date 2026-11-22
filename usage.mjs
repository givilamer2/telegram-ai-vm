import { randomUUID } from 'node:crypto';
import { estimateQuota, observeQuota } from './quota-estimate.mjs';

const TOKEN_FIELDS = ['totalTokens', 'inputTokens', 'cachedInputTokens', 'outputTokens', 'reasoningOutputTokens'];
const LIVE_QUOTA_INTERVAL = 30_000;
const numeric = value => typeof value === 'number' && Number.isFinite(value);
const number = value => numeric(value) ? value.toLocaleString('en-US') : 'unavailable';
const remaining = value => Math.max(0, Math.min(100, 100 - value));

export function duration(ms) {
  if (!numeric(ms) || ms < 0) return 'unavailable';
  const seconds = Math.round(ms / 1000);
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

function windowName(window, fallback) {
  if (window.windowDurationMins === 300) return '5-hour';
  if (window.windowDurationMins === 10080) return 'Weekly';
  return numeric(window.windowDurationMins) ? `${window.windowDurationMins}-minute` : fallback;
}

export function buckets(snapshot) {
  const all = snapshot?.rateLimitsByLimitId;
  if (all && Object.keys(all).length) return Object.entries(all);
  return snapshot?.rateLimits ? [[snapshot.rateLimits.limitId || 'codex', snapshot.rateLimits]] : [];
}

function date(timestamp, timeZone) {
  if (!numeric(timestamp)) return 'time unavailable';
  return new Intl.DateTimeFormat('en-GB', { timeZone, dateStyle: 'medium', timeStyle: 'short' }).format(new Date(timestamp * 1000));
}

export function formatLimits(snapshot, timeZone = 'Europe/Berlin') {
  const lines = ['Account limits'];
  for (const [id, bucket] of buckets(snapshot)) {
    lines.push(`\n${bucket.limitName || id}:`);
    const windows = [bucket.primary, bucket.secondary].filter(Boolean);
    if (!windows.length) lines.push('Quota windows unavailable.');
    windows.forEach((window, i) => lines.push(`${windowName(window, i ? 'Secondary' : 'Primary')}: ${numeric(window.usedPercent) ? `${remaining(window.usedPercent)}% left` : 'unavailable'}; resets ${date(window.resetsAt, timeZone)}`));
  }
  if (!buckets(snapshot).length) lines.push('Quota windows unavailable for this account.');
  const count = snapshot?.rateLimitResetCredits?.availableCount;
  lines.push(`\nAvailable resets: ${number(count)}`);
  for (const credit of snapshot?.rateLimitResetCredits?.credits || []) {
    if (credit.status === 'available') lines.push(`${credit.title || 'Rate-limit reset'}${numeric(credit.expiresAt) ? ` — expires ${date(credit.expiresAt, timeZone)}` : ''}`);
  }
  lines.push(`Times: ${timeZone}. Percentages are rounded by the service.`);
  return lines.join('\n');
}

/** Compare only the same bucket and window; never treat a reset as negative use. */
function quotaDelta(before, after) {
  if (!before || !after || !numeric(before.usedPercent) || !numeric(after.usedPercent)
      || !numeric(before.resetsAt) || before.resetsAt !== after.resetsAt
      || !numeric(before.windowDurationMins) || before.windowDurationMins !== after.windowDurationMins
      || after.usedPercent < before.usedPercent) return null;
  return after.usedPercent - before.usedPercent;
}

export function quotaChanges(before, after) {
  const previous = new Map(buckets(before));
  const lines = [];
  for (const [id, bucket] of buckets(after)) {
    for (const field of ['primary', 'secondary']) {
      const window = bucket[field];
      if (!window) continue;
      const change = quotaDelta(previous.get(id)?.[field], window);
      const delta = change !== null ? `${change} percentage point${change === 1 ? '' : 's'}` : 'change unavailable (missing data or window changed)';
      lines.push(`${bucket.limitName || id} ${windowName(window, field)}: ${delta}; ${numeric(window.usedPercent) ? `${remaining(window.usedPercent)}% left` : 'remaining unavailable'}`);
    }
  }
  if (before?.accountId && after?.accountId && before.accountId !== after.accountId) return ['Quota change unavailable: account changed.'];
  return lines.length ? lines : ['Quota change unavailable.'];
}

function taskQuota(state, { run, after, model, tier, tokens, now, learn = false, includeRemaining = false, stale = false }) {
  const before = run?.before;
  const accountChanged = before?.accountId && after?.accountId && before.accountId !== after.accountId;
  const previous = accountChanged ? undefined : new Map(buckets(before)).get('codex');
  const latest = new Map(buckets(after)).get('codex');
  const account = JSON.stringify([before?.accountId ?? after?.accountId ?? run?.threadId,
    latest?.planType ?? previous?.planType]);
  for (const field of ['primary', 'secondary']) {
    const window = latest?.[field];
    const change = quotaDelta(previous?.[field], window);
    if (change === null) continue;
    if (learn) observeQuota(state, { account, model, tier, before: previous[field], after: window, change, tokens, now });
    const name = windowName(window, field);
    const left = includeRemaining ? ` · ${remaining(window.usedPercent)}% left${stale ? ' at last check' : ''}` : '';
    if (change > 0) return `${change.toFixed(2)}% of ${name} quota observed${left}`;
    const estimate = estimateQuota(state, { account, model, tier, window, tokens, now });
    if (estimate === null) return `${name} quota estimate calibrating${left}`;
    const formatted = estimate < 0.005 ? '<0.01' : `~${estimate.toFixed(2)}`;
    return `${formatted}% of ${name} quota estimated${left}`;
  }
  if (learn) observeQuota(state, { change: null });
  if (includeRemaining) {
    for (const field of ['primary', 'secondary']) {
      const window = latest?.[field];
      if (numeric(window?.usedPercent)) {
        return `${windowName(window, field)} quota change unavailable · ${remaining(window.usedPercent)}% left${stale ? ' at last check' : ''}`;
      }
    }
  }
  return null;
}

export function tokenDifference(total, baseline) {
  if (!total || !baseline) return null;
  const result = {};
  for (const field of TOKEN_FIELDS) {
    if (!numeric(total[field]) || !numeric(baseline[field]) || total[field] < baseline[field]) return null;
    result[field] = total[field] - baseline[field];
  }
  return result;
}

export function formatReport(report) {
  const lines = [`Prompt usage (${report.status})`, `Elapsed: ${duration(report.durationMs)} (includes tools and approval waits)`];
  if (report.model) lines.push(`Coordinator model: ${report.model}`);
  if (typeof report.estimatedCost === 'number') {
    lines.push(`Estimated coordinator model cost: $${report.estimatedCost.toFixed(4)} at API rates. Worker and tool usage may be separate.`);
  }
  const tokens = report.tokens;
  if (tokens) {
    lines.push(`Tokens: ${number(tokens.totalTokens)} total`, `Input: ${number(tokens.inputTokens)}; cached input: ${number(tokens.cachedInputTokens)}`, `Output: ${number(tokens.outputTokens)}; reasoning: ${number(tokens.reasoningOutputTokens)}`);
    lines.push('Cached input is included in input; reasoning is included in output.');
  } else lines.push('Tokens: unavailable for this prompt.');
  lines.push(...report.quota, 'Quota changes are account-wide rounded observations, not an exact per-prompt charge. Other sessions and delayed reporting can affect them.');
  return lines.join('\n');
}

export class Usage {
  current = null;
  totals = new Map();

  constructor({ state, save, send, getClient, isBusy, timeZone = 'Europe/Berlin', now = Date.now }) {
    Object.assign(this, { state, save, send, getClient, isBusy, timeZone, now });
    state.usageReports ??= true;
  }

  async rates() { return (await this.getClient()).call('account/rateLimits/read'); }

  async limits() {
    const snapshot = await this.rates();
    const rows = [[{ text: 'Refresh limits', callback_data: 'usage:limits' }]];
    const pending = this.state.resetAttempt?.status === 'pending';
    if (pending || snapshot.rateLimitResetCredits?.availableCount > 0) rows.push([{ text: pending ? 'Review pending reset' : 'Yes, review reset', callback_data: 'usage:reset' }]);
    const prompt = pending || snapshot.rateLimitResetCredits?.availableCount > 0 ? '\n\nWould you like to review using a reset?' : '\n\nNo earned reset is available right now.';
    await this.send(formatLimits(snapshot, this.timeZone) + prompt, { reply_markup: { inline_keyboard: rows } });
  }

  async menu() {
    await this.send(`After-prompt usage summaries: ${this.state.usageReports ? 'ON' : 'OFF'}.\nIncludes tokens, elapsed time and observed quota changes.${this.state.lastUsage ? '\n\n' + formatReport(this.state.lastUsage) : '\nNo prompt measured yet.'}`, {
      reply_markup: { inline_keyboard: [[
        { text: this.state.usageReports ? 'Turn summaries off' : 'Turn summaries on', callback_data: `usage:reports:${this.state.usageReports ? 'off' : 'on'}` },
        { text: 'Account limits', callback_data: 'usage:limits' },
      ]] },
    });
  }

  async toggle(enabled) {
    const previous = this.state.usageReports;
    this.state.usageReports = enabled;
    try { await this.save(); } catch (error) { this.state.usageReports = previous; throw error; }
    await this.send(`After-prompt usage summaries ${enabled ? 'ON' : 'OFF'}. Saved across restarts.`);
  }

  async begin(threadId, startedMs = this.now()) {
    const run = { threadId, startedMs, baseline: this.totals.get(threadId) || null, total: null, before: null };
    this.current = run;
    await this.refreshLiveRates();
    run.before = run.liveRates ?? null;
  }

  async refreshLiveRates() {
    const run = this.current;
    if (!run || run.quotaReadPending || this.now() < (run.nextQuotaReadAt ?? 0)) return;
    run.quotaReadPending = true;
    try {
      run.liveRates = await this.rates();
      run.quotaReadAt = this.now();
    } catch { /* Keep the last successful reading for this task. */ }
    finally {
      run.quotaReadPending = false;
      run.nextQuotaReadAt = this.now() + LIVE_QUOTA_INTERVAL;
    }
  }

  liveQuota() {
    const run = this.current;
    const limits = buckets(run?.liveRates);
    const lines = [];
    for (const [id, bucket] of limits) {
      for (const [field, fallback] of [['primary', 'Primary'], ['secondary', 'Secondary']]) {
        const window = bucket[field];
        if (!numeric(window?.usedPercent)) continue;
        const left = remaining(window.usedPercent);
        const name = windowName(window, fallback);
        const label = id === 'codex' ? name : `${bucket.limitName || id} · ${name}`;
        lines.push(`${label} · ${100 - left}% used · ${left}% left`);
      }
    }
    if (!lines.length) return [run?.quotaReadPending ? 'Checking…' : 'Unavailable'];
    if (this.now() - run.quotaReadAt > 2 * LIVE_QUOTA_INTERVAL) lines.push('Last available reading');
    return lines;
  }

  currentTaskQuota(model, tier) {
    return taskQuota(this.state, {
      run: this.current, after: this.current?.liveRates, model, tier, tokens: this.currentTokens(), now: this.now(),
    });
  }

  event(message) {
    const params = message.params || {};
    if (message.method === 'turn/started' && this.current?.threadId === params.threadId) this.current.turnId = params.turn.id;
    if (message.method !== 'thread/tokenUsage/updated') return;
    const usage = params.tokenUsage;
    if (!usage?.total) return;
    const run = this.current;
    if (run?.threadId === params.threadId && run.turnId === params.turnId) {
      // `last` covers one model call, not the whole prompt. Derive a missing
      // baseline from the first update, then subtract cumulative totals at end.
      if (!run.sawUsage && !run.baseline) run.baseline = tokenDifference(usage.total, usage.last);
      run.sawUsage = true;
      run.total = structuredClone(usage.total);
    }
    this.totals.set(params.threadId, structuredClone(usage.total));
  }

  async finish(params, { notify = true, model, tier, estimatedCost, onQuota, mixedModels = false } = {}) {
    const run = this.current;
    if (!run || run.threadId !== params.threadId || (run.turnId && run.turnId !== params.turn.id)) return;
    this.current = null;
    let after;
    const elapsed = this.now() - run.startedMs;
    try { after = await this.rates(); } catch { /* Show unavailable, never invent percentages. */ }
    const tokens = tokenDifference(run.total, run.baseline);
    if (!after) observeQuota(this.state, { change: null });
    const quota = taskQuota(this.state, { run, after: after ?? run.liveRates, model: mixedModels ? undefined : model,
      tier, tokens, now: this.now(), learn: Boolean(after), includeRemaining: true, stale: !after,
    });
    const report = {
      status: params.turn.status, durationMs: elapsed,
      tokens, quota: quotaChanges(run.before, after),
      ...(model && { model }),
      ...(typeof estimatedCost === 'number' && { estimatedCost }),
    };
    this.state.lastUsage = report;
    await this.save();
    await onQuota?.(quota ?? (after ? null : undefined));
    if (notify && this.state.usageReports) await this.send(formatReport(report));
  }

  currentTokens() {
    return this.current ? tokenDifference(this.current.total, this.current.baseline) : null;
  }

  cancelMeasurement() { this.current = null; }

  resetButtons(attempt, retry = false) {
    const rows = [[{ text: retry ? 'Retry same reset attempt' : 'Use 1 reset', callback_data: `usage:confirm:${attempt.key}` }]];
    if (!retry) rows[0].push({ text: 'Cancel', callback_data: `usage:cancel:${attempt.key}` });
    return { reply_markup: { inline_keyboard: rows } };
  }

  async prepareReset() {
    if (this.isBusy()) { await this.send('Wait for the current task to finish before using a reset.'); return; }
    const pending = this.state.resetAttempt;
    if (pending?.status === 'pending') {
      await this.send('A previous reset attempt has an unknown result. Retry that same attempt to safely resolve it; this reuses its saved request ID.', this.resetButtons(pending, true)); return;
    }
    const snapshot = await this.rates();
    const count = snapshot.rateLimitResetCredits?.availableCount;
    if (!numeric(count) || count <= 0) { await this.send(`Available resets: ${number(count)}. No reset can be offered right now.`); return; }
    const credits = (snapshot.rateLimitResetCredits.credits || []).filter(credit => credit.status === 'available' && credit.resetType === 'codexRateLimits' && (!numeric(credit.expiresAt) || credit.expiresAt * 1000 > this.now()));
    credits.sort((a, b) => (a.expiresAt ?? Infinity) - (b.expiresAt ?? Infinity));
    const credit = credits[0];
    const attempt = { key: randomUUID(), ...(credit ? { creditId: credit.id } : {}), accountId: snapshot.accountId || null, status: 'prepared', expires: this.now() + 10 * 60_000 };
    this.state.resetAttempt = attempt;
    await this.save();
    await this.send(`${formatLimits(snapshot, this.timeZone)}\n\nUse ONE earned reset?\n${credit?.title || 'The service will choose the next available reset.'}${credit?.description ? '\n' + credit.description : ''}\nThis consumes a reset if the service finds an eligible window. This confirmation expires in 10 minutes.`, this.resetButtons(attempt));
  }

  async confirmReset(key) {
    const attempt = this.state.resetAttempt;
    if (!attempt || attempt.key !== key || !['prepared', 'pending'].includes(attempt.status)) { await this.send('This reset confirmation is no longer active. Use /limits to review a new one.'); return; }
    if (this.isBusy()) { await this.send('Wait for the current task to finish before using a reset.'); return; }
    if (attempt.status === 'prepared' && attempt.expires < this.now()) { await this.send('Reset confirmation expired. Use /limits to review a reset again.'); return; }
    const snapshot = await this.rates();
    if (attempt.accountId && attempt.accountId !== snapshot.accountId) { await this.send('The signed-in account changed. This reset attempt cannot be used.'); return; }
    // Persist the UUID BEFORE transmitting. An ambiguous failure keeps it for
    // retry, including after a restart, so two clicks cannot spend two credits.
    attempt.status = 'pending';
    await this.save();
    let result;
    try {
      result = await (await this.getClient()).call('account/rateLimitResetCredit/consume', {
        idempotencyKey: attempt.key, ...(attempt.creditId ? { creditId: attempt.creditId } : {}),
      });
    } catch {
      await this.send('The reset result is unknown. Retry the SAME attempt; do not create another reset request.', this.resetButtons(attempt, true)); return;
    }
    if (!['reset', 'alreadyRedeemed', 'nothingToReset', 'noCredit'].includes(result.outcome)) {
      await this.send('The service returned an unknown reset result. Retry the same attempt to resolve it.', this.resetButtons(attempt, true)); return;
    }
    attempt.status = 'done'; attempt.outcome = result.outcome;
    await this.save();
    const messages = {
      reset: 'One earned reset was used successfully.',
      alreadyRedeemed: 'This same reset attempt already succeeded. No additional reset was used.',
      nothingToReset: 'The service found no eligible window to reset.',
      noCredit: 'The service reports that no earned resets are available.',
    };
    await this.send(messages[result.outcome]);
    try { await this.limits(); } catch { await this.send('Could not refresh limits. Use /limits to check them.'); }
  }

  async command(text) {
    const [command, ...args] = text.trim().split(/\s+/);
    if (!['/limits', '/reset', '/resets', '/usage', '/stats'].includes(command)) return false;
    try {
      if (['/usage', '/stats'].includes(command)) {
        if (!args.length) await this.menu();
        else if (args.length === 1 && ['on', 'off'].includes(args[0])) await this.toggle(args[0] === 'on');
        else await this.send('Use /usage, /usage on or /usage off.');
      } else if (args.length) await this.send('Use /limits to view quotas or /reset to review using one earned reset.');
      else if (command === '/limits') await this.limits();
      else await this.prepareReset();
    } catch { await this.send('Account usage is unavailable right now. Please try again; no new reset was automatically attempted.'); }
    return true;
  }

  /** The bridge verifies the owner before forwarding any callback here. */
  async callback(data) {
    if (!data?.startsWith('usage:')) return false;
    const [, action, value] = data.split(':');
    try {
      if (action === 'menu') await this.menu();
      else if (action === 'limits') await this.limits();
      else if (action === 'reports' && ['on', 'off'].includes(value)) await this.toggle(value === 'on');
      else if (action === 'reset') await this.prepareReset();
      else if (action === 'confirm') await this.confirmReset(value);
      else if (action === 'cancel') {
        const attempt = this.state.resetAttempt;
        if (attempt?.key === value && attempt.status === 'prepared') { attempt.status = 'cancelled'; await this.save(); await this.send('Reset cancelled. No reset used.'); }
        else await this.send('That confirmation is no longer cancellable. Use /limits to check the account.');
      }
    } catch { await this.send('Could not complete this account action. Use /limits to check its status.'); }
    return true;
  }
}
