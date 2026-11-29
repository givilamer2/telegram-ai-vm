import { telegramMessages } from './telegram.mjs';
import { duration } from './usage.mjs';

const phaseColors = {
  Completed: '🟢', Finished: '🟢', 'Waiting for approval': '🟡', 'Waiting for an answer': '🟡',
  Stopped: '⚪', 'Bridge stopped': '⚪', Failed: '🔴', Disconnected: '🔴',
  'Could not connect': '🔴', 'Could not start': '🔴',
};

const animationFrames = ['◐', '◓', '◑', '◒'];
const statusInterval = 4_000;

export function recordTaskActivity(job, label, now = Date.now()) {
  if (!job) return;
  const characters = Array.from(label.replace(/\s+/g, ' ').trim());
  const text = characters.length > 180 ? `${characters.slice(0, 179).join('')}…` : characters.join('');
  const entries = job.activity ??= [];
  if (!text || entries.at(-1)?.text === text) return;
  entries.push({ elapsed: Math.max(0, now - job.startedAt), text });
}

export function steerText(text = '') {
  const command = /^\/steer(?:@[\w]+)?(?:\s+([\s\S]*))?$/i.exec(text.trim());
  return command ? (command[1] ?? '').trim() : null;
}

export function checkpointSteering(update, target, latestBotMessageId, botId, answeringQuestion, workingMessageId) {
  const message = update.message;
  if (!target || !message || answeringQuestion) return update;
  const text = message.text?.trim();
  if (!text) return update;
  if (steerText(text) !== null) return { ...update, steerTarget: target };
  const reply = message.reply_to_message;
  if (!text.startsWith('/') && reply?.message_id && reply.from?.id === botId
      && [latestBotMessageId, workingMessageId].includes(reply.message_id)) {
    return { ...update, steerTarget: target, autoSteer: true };
  }
  return update;
}

export async function steerTurn(client, target, text, userMessageId) {
  const { turnId } = await client.call('turn/steer', {
    threadId: target.threadId, expectedTurnId: target.turnId,
    input: [{ type: 'text', text }], clientUserMessageId: userMessageId,
  });
  return turnId === target.turnId;
}

export function taskSummary(prompt) {
  if (prompt?.quiet) return 'Scheduled check';
  if (prompt?.audio) return 'Voice or audio message';
  if (prompt?.attachment) return 'Attachment';
  const text = typeof prompt === 'string' ? prompt : prompt?.text;
  const summary = text?.replace(/^Current Telegram message:\n/, '')
    .split('\n\nTelegram reply context', 1)[0].replace(/\s+/g, ' ').trim();
  const characters = Array.from(summary || 'Model task');
  return characters.length <= 120 ? characters.join('') : `${characters.slice(0, 119).join('')}…`;
}

export function formatTaskHeading(job, now = Date.now()) {
  const elapsedMs = Math.max(0, (job.finishedAt ?? now) - job.startedAt);
  const elapsed = duration(elapsedMs);
  const color = phaseColors[job.phase] ?? '🔵';
  const frame = animationFrames[Math.floor(elapsedMs / statusInterval) % animationFrames.length];
  const quota = job.taskQuota ?? 'Model usage unavailable';
  return `${color} **${job.phase}** · \`${elapsed}\` · ${frame} ${quota}`;
}

function formatTaskTiming(timing) {
  const filled = Math.floor(timing.fraction * 10);
  const bar = `\`${'▰'.repeat(filled)}${'▱'.repeat(10 - filled)}\``;
  if (timing.paused) return `${bar} · ETA paused`;
  if (timing.remainingMs === null) return `${bar} · Taking longer than estimated`;
  const rounded = Math.ceil(timing.remainingMs / 5000) * 5000;
  return `${bar} · ~${duration(rounded)} left${timing.calibrated ? '' : ' (rough estimate)'}`;
}

export function formatTaskStatus(job, queued, now = Date.now()) {
  if (!job) return `⚪ **Idle**\n**Queue** · ${queued} pending`;
  const model = [job.modelName || job.model, job.effort && `${job.effort} reasoning`].filter(Boolean).join(' · ');
  const latest = job.activity?.at(-1)?.text ?? job.phase;
  const frame = animationFrames[Math.floor(Math.max(0, now - job.startedAt) / statusInterval) % animationFrames.length];
  return [
    formatTaskHeading(job, now),
    ...(!job.replyToMessageId && job.summary ? [job.summary] : []),
    ...(model ? [`**Model** · ${model}`] : []),
    `**Queue** · ${queued} pending`,
    ...(job.taskTokens != null ? [`**Task tokens** · ${job.taskTokens.toLocaleString('en-US')}`] : []),
    ...(job.quota?.length ? ['', '**Provider usage**', ...job.quota] : []),
    ...(job.timing ? ['', formatTaskTiming(job.timing)] : []),
    ...(job.finishedAt == null ? ['', `**Current action** · ${frame} ${latest}`] : []),
  ].join('\n');
}

function buttons(turnId) {
  const controls = turnId ? [[
    { text: 'Steer', style: 'primary', callback_data: `task:steer:${turnId}` },
    { text: 'Stop', style: 'danger', callback_data: `task:stop:${turnId}` },
    { text: 'Manage queue', callback_data: 'queue:show' },
  ]] : [];
  controls.push([{
    text: 'Show full history', callback_data: 'task:activity',
  }]);
  return { inline_keyboard: controls };
}

export class TaskStatusPanel {
  constructor({ send, edit, remove, now = Date.now }) {
    this.send = send;
    this.edit = edit;
    this.remove = remove;
    this.now = now;
  }

  isShowing(job) { return Boolean(job && this.panel?.job === job); }

  messageIdFor(job) { return this.isShowing(job) ? this.panel.messageId : undefined; }

  async show(job, snapshot, queued, turnId, reply) {
    if (!job) { await this.send(formatTaskStatus(null, queued), reply); return; }
    if (this.panel?.job === job) {
      this.tick(job, snapshot, queued, turnId, true);
      await this.send('The live task status is updating above.', reply);
      return;
    }
    const panel = { job, snapshot, queued, turnId, renderedTurnId: turnId, nextAt: this.now() + statusInterval,
      renderedActivity: snapshot.activity?.at(-1),
    };
    this.panel = panel;
    const replyParameters = job.replyToMessageId
      ? { message_id: job.replyToMessageId, allow_sending_without_reply: true }
      : reply?.reply_parameters;
    panel.ready = this.send(formatTaskStatus(snapshot, queued, this.now()), {
      ...reply, reply_parameters: replyParameters, reply_markup: buttons(turnId),
    }).then(ids => { [panel.messageId] = ids ?? []; });
    try { await panel.ready; }
    catch (error) {
      if (this.panel === panel) this.panel = undefined;
      throw error;
    }
  }

  tick(job, snapshot, queued, turnId, refresh = false) {
    const panel = this.panel;
    if (!panel || panel.job !== job) return;
    Object.assign(panel, { snapshot, queued, turnId });
    const now = this.now();
    const changed = panel.renderedActivity !== snapshot.activity?.at(-1) || panel.renderedTurnId !== turnId;
    if (!panel.messageId || panel.editing || now < (panel.retryAt ?? 0) || (now < panel.nextAt && !refresh && !changed)) return;
    panel.nextAt = now + statusInterval;
    void this.refresh(panel);
  }

  async finish(job) {
    const panel = this.panel;
    if (!panel || panel.job !== job) return;
    this.panel = undefined;
    await panel.ready;
    await panel.editing;
    if (panel.messageId) await this.remove(panel.messageId);
  }

  async showHistory(messageId) {
    const panel = this.panel?.messageId === messageId ? this.panel : undefined;
    if (!panel) return false;
    const entries = panel.job.activity?.map(({ elapsed, text }) => `\`${duration(elapsed)}\` · ${text}`) ?? [];
    await this.send(['**Activity history**', '',
      ...(entries.length ? entries : ['Waiting for activity…']),
    ].join('\n'), { reply_parameters: { message_id: messageId, allow_sending_without_reply: true } });
    return true;
  }

  async refresh(panel) {
    while (panel.editing) await panel.editing;
    panel.editing = this.update(panel);
    try { await panel.editing; }
    finally { panel.editing = undefined; }
  }

  async update(panel) {
    const { snapshot, queued, turnId } = panel;
    const latest = snapshot.activity?.at(-1);
    const [message] = telegramMessages(formatTaskStatus(snapshot, queued, this.now()));
    try {
      await this.edit({ message_id: panel.messageId, ...message, reply_markup: buttons(turnId) });
      panel.renderedTurnId = turnId;
      panel.renderedActivity = latest;
    } catch (error) {
      if (error.retryAfter) panel.retryAt = this.now() + error.retryAfter * 1000;
    }
  }
}
