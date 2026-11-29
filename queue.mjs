import { randomUUID } from 'node:crypto';
import { taskSummary } from './task-status.mjs';
import { withReplyContext } from './telegram.mjs';
import { scheduledPrompt } from './schedule.mjs';

export function queueItem(prompt, fields = {}) {
  const item = typeof prompt === 'string' ? { text: prompt } : prompt;
  return { ...item, queueId: item.queueId ?? randomUUID(), ...fields };
}

export function updateQueueText(item, value) {
  const text = value.trim();
  if (item.audio || item.attachment) return { ...item, caption: text };
  return { ...item, text: scheduledPrompt(withReplyContext(text, item.replyContext), item.quiet) };
}

function queueButtons(item) {
  return [
    { text: 'Edit', style: 'primary', callback_data: `queue:edit:${item.queueId}` },
    { text: 'Cancel', style: 'danger', callback_data: `queue:cancel:${item.queueId}` },
  ];
}

export function formatQueue(items) {
  return items.map((item, index) => ({
    text: `**Queued task ${index + 1}**\n${taskSummary(item.caption || item.attachment?.name || item)}`,
    reply_markup: { inline_keyboard: [queueButtons(item)] },
  }));
}
