import { randomUUID } from 'node:crypto';
import { mkdir, readdir, readFile, rename, unlink, writeFile } from 'node:fs/promises';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const entryPoint = fileURLToPath(import.meta.url);
const inbox = join(process.env.TELEGRAM_BRIDGE_STATE_DIR || dirname(entryPoint), 'schedule-inbox');
const minimumInterval = 60_000;
export const noAlert = 'NO_ALERT';

export function scheduledPrompt(text, quiet) {
  return quiet
    ? `${text}\n\nFor this scheduled check, reply with exactly ${noAlert} if the condition for notifying me is unmet. Otherwise send the alert as your final response.`
    : text;
}

export function formatSchedules(schedules, timeZone = 'Europe/Berlin') {
  if (!schedules.length) return 'No upcoming schedules.';

  const date = new Intl.DateTimeFormat('en-GB', {
    timeZone, weekday: 'short', day: 'numeric', month: 'short', year: 'numeric',
    hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  });
  const labels = { reminder: 'Reminder', prompt: 'Model task', check: 'Conditional alert' };
  const intervals = [['day', 1_440], ['hour', 60], ['minute', 1]];
  const entries = schedules.toSorted((a, b) => a.nextAt - b.nextAt).map(job => {
    const minutes = job.intervalMs / minimumInterval;
    const [unit, size] = intervals.find(([, size]) => minutes % size === 0) ?? intervals.at(-1);
    const repeat = job.intervalMs
      ? `Every ${minutes / size} ${unit}${minutes === size ? '' : 's'}`
      : 'One time';
    return [
      `${labels[job.kind]} · ${repeat}`,
      `Next run ${date.format(job.nextAt)}`,
      job.text,
      `ID ${job.id}`,
    ].join('\n');
  });
  return [`Upcoming schedules (${timeZone})`, ...entries].join('\n\n');
}

export function createSchedule(kind, when, text, intervalMinutes = 0) {
  const nextAt = Date.parse(when);
  const intervalMs = Number(intervalMinutes) * minimumInterval;
  if (!['reminder', 'prompt', 'check'].includes(kind)) throw new Error('Use reminder, prompt, or check.');
  if (!/T.*(?:Z|[+-]\d{2}:\d{2})$/i.test(when) || !Number.isFinite(nextAt)) {
    throw new Error('Use an ISO date and time with Z or an explicit UTC offset.');
  }
  if (!text?.trim()) throw new Error('Enter reminder text or a model prompt.');
  if (!Number.isSafeInteger(intervalMs) || (intervalMs !== 0 && intervalMs < minimumInterval)) {
    throw new Error('Use a repeat interval of at least one minute, or zero for a one-time schedule.');
  }
  return { id: randomUUID(), kind, nextAt, intervalMs, text };
}

export async function submitSchedule(schedule, directory = inbox) {
  await mkdir(directory, { recursive: true });
  const path = join(directory, schedule.id + '.json');
  await writeFile(path + '.tmp', JSON.stringify(schedule), { flag: 'wx' });
  await rename(path + '.tmp', path);
}

export async function importSchedules(state, save, directory = inbox) {
  const names = await readdir(directory).catch(error => {
    if (error.code === 'ENOENT') return [];
    throw error;
  });
  for (const name of names.filter(name => /^[\da-f-]{36}\.json$/.test(name))) {
    const path = join(directory, name);
    const schedule = JSON.parse(await readFile(path, 'utf8'));
    if (!state.schedules.some(job => job.id === schedule.id)) {
      state.schedules.push(schedule);
      try { await save(); }
      catch (error) { state.schedules.pop(); throw error; }
    }
    await unlink(path);
  }
}

export async function dispatchSchedules(state, save, send, now = Date.now()) {
  let queued = false;
  const due = state.schedules.filter(job => job.nextAt <= now).sort((a, b) => a.nextAt - b.nextAt);
  for (const job of due) {
    const previous = state.schedules;
    state.schedules = job.intervalMs
      ? previous.map(item => item.id === job.id ? {
        ...item, nextAt: job.nextAt + (Math.floor((now - job.nextAt) / job.intervalMs) + 1) * job.intervalMs,
      } : item)
      : previous.filter(item => item.id !== job.id);
    const enqueue = job.kind !== 'reminder' && !state.pendingPrompts.some(prompt => prompt.scheduleId === job.id);
    if (enqueue) {
      const quiet = job.kind === 'check';
      const text = scheduledPrompt(job.text, quiet);
      state.pendingPrompts.push({ text, quiet, scheduleId: job.id });
    }
    // Keep failed reminder deliveries eligible for retry. Prompt delivery and
    // schedule advancement commit together, before the model can start the prompt.
    try {
      if (job.kind === 'reminder') await send(job.text);
      await save();
    } catch (error) {
      state.schedules = previous;
      if (enqueue) state.pendingPrompts.pop();
      throw error;
    }
    queued ||= enqueue;
  }
  return queued;
}

if (process.argv[1] && resolve(process.argv[1]) === entryPoint) {
  try {
    const [kind, when, text, intervalMinutes] = process.argv.slice(2);
    const schedule = createSchedule(kind, when, text, intervalMinutes);
    await submitSchedule(schedule);
    console.log(`Queued schedule ${schedule.id} for ${new Date(schedule.nextAt).toISOString()}`);
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
