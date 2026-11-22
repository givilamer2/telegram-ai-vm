import { estimateModelCost } from './budget.mjs';

const sampleLimit = 7;
const calibrationLimit = 8;
const maxSampleAge = 14 * 86_400_000;

function calibrationKey(account, model, tier, window) {
  if (!account || !model || !Number.isFinite(window?.windowDurationMins)) return null;
  return JSON.stringify([account, model, tier ?? 'default', window.windowDurationMins]);
}

export function observeQuota(state, { account, model, tier, before, after, change, tokens, now }) {
  const key = calibrationKey(account, model, tier, after);
  const work = estimateModelCost(model, tokens, { longContext: false });
  let calibrations = state.quotaCalibrations ?? [];
  const existing = calibrations.find(entry => entry.key === key);
  const continuous = existing?.pending && calibrations[0] === existing
    && existing.pending.resetsAt === before?.resetsAt && existing.pending.used === before?.usedPercent;
  if (change === null || !(work > 0) || !key || after.usedPercent >= 100) {
    if (calibrations[0]?.pending) delete calibrations[0].pending;
    return;
  }
  const pending = {
    resetsAt: after.resetsAt, used: after.usedPercent,
    work: work + (continuous ? existing.pending.work : 0),
    change: change + (continuous ? existing.pending.change : 0),
  };
  const samples = existing?.samples.filter(sample => now - sample.at <= maxSampleAge) ?? [];
  if (calibrations[0]?.pending) delete calibrations[0].pending;
  const entry = { key, samples };
  if (pending.change >= 2) {
    samples.push({ work: pending.work, change: pending.change, at: now });
    if (samples.length > sampleLimit) samples.shift();
  } else entry.pending = pending;
  calibrations = [entry, ...calibrations.filter(item => item.key !== key)].slice(0, calibrationLimit);
  state.quotaCalibrations = calibrations;
}

export function estimateQuota(state, { account, model, tier, window, tokens, now }) {
  const key = calibrationKey(account, model, tier, window);
  const work = estimateModelCost(model, tokens, { longContext: false });
  if (!key || !(work > 0)) return null;
  const samples = state.quotaCalibrations?.find(entry => entry.key === key)?.samples ?? [];
  const rates = samples.filter(sample => now - sample.at <= maxSampleAge && sample.work > 0)
    .map(sample => sample.change / sample.work).sort((a, b) => a - b);
  if (!rates.length) return null;
  const middle = Math.floor(rates.length / 2);
  const rate = (rates[middle] + rates[Math.ceil(rates.length / 2) - 1]) / 2;
  return Math.min(100, work * rate);
}
