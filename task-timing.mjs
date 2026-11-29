const longTaskMs = 30_000;
const maxSamples = 80;
const startingEstimates = { text: 55_000, tools: 90_000, media: 120_000 };

function taskKind(job) {
  return job.hasMedia ? 'media' : job.usedTools ? 'tools' : 'text';
}

export function trackTaskWait(job, waiting, now) {
  if (waiting) {
    job.waitStartedAt ??= now;
  } else if (job.waitStartedAt !== undefined) {
    job.waitMs = (job.waitMs ?? 0) + Math.max(0, now - job.waitStartedAt);
    delete job.waitStartedAt;
  }
}

function workingTime(job, now) {
  return Math.max(0, now - job.startedAt - (job.waitMs ?? 0)
    - (job.waitStartedAt === undefined ? 0 : Math.max(0, now - job.waitStartedAt)));
}

export function recordTaskDuration(state, job) {
  if (!job || job.phase !== 'Completed') return;
  const elapsed = workingTime(job, job.finishedAt);
  if (!Number.isFinite(elapsed) || elapsed <= 0) return;
  const entry = { kind: taskKind(job), model: job.model, elapsed };
  state.taskTimingHistory = [...(state.taskTimingHistory ?? []), entry].slice(-maxSamples);
}

function median(values) {
  const sorted = values.slice().sort((a, b) => a - b);
  const middle = Math.floor(sorted.length / 2);
  return (sorted[middle] + sorted[Math.ceil(sorted.length / 2) - 1]) / 2;
}

export function estimateTaskTiming(history, job, now) {
  const kind = taskKind(job);
  const matching = (history ?? []).filter(sample => sample.kind === kind && sample.elapsed > 0);
  const sameModel = matching.filter(sample => sample.model === job.model);
  const samples = sameModel.length >= 3 ? sameModel : matching;
  const calibrated = samples.length >= 3;
  const elapsed = workingTime(job, now);
  let total = calibrated ? median(samples.map(sample => sample.elapsed)) : startingEstimates[kind];
  if (elapsed < longTaskMs && total < longTaskMs * 2) return null;
  if (elapsed >= total && calibrated) {
    const longer = samples.filter(sample => sample.elapsed > elapsed + 4000);
    if (longer.length >= 2) total = median(longer.map(sample => sample.elapsed));
  }
  return {
    fraction: Math.min(0.9, elapsed / total),
    remainingMs: elapsed < total ? total - elapsed : null,
    paused: job.waitStartedAt !== undefined,
    calibrated,
  };
}
