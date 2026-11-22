import { readFile, writeFile, rename, open, unlink } from 'node:fs/promises';
import { randomBytes, randomInt, timingSafeEqual } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { join, dirname } from 'node:path';
import { Codex, resolveCodexExecutable } from './codex.mjs';
import { Telegram, TelegramActivity, isOwner, replyContext, withReplyContext } from './telegram.mjs';
import { estimateModelCost } from './budget.mjs';
import { Settings } from './settings.mjs';
import { Usage } from './usage.mjs';
import { applyPermissionDefault, Threads, MODES, modeParams, permissionFor, verifyMode } from './threads.mjs';
import { dispatchSchedules, formatSchedules, importSchedules, noAlert } from './schedule.mjs';
import { audioPrompt, transcribeAudio } from './audio.mjs';
import { attachmentPrompt, attachmentTask, saveAttachment } from './attachment.mjs';
import { TelegramInbox } from './inbox.mjs';
import { Questions } from './questions.mjs';
import { checkpointSteering, formatTaskHeading, formatTaskStatus, recordTaskActivity, steerText, steerTurn, taskSummary, TaskStatusPanel } from './task-status.mjs';
import { formatQueue, queueItem, updateQueueText } from './queue.mjs';
import { estimateTaskTiming, recordTaskDuration, trackTaskWait } from './task-timing.mjs';

const directory = dirname(fileURLToPath(import.meta.url));
const stateDirectory = process.env.TELEGRAM_BRIDGE_STATE_DIR || directory;
const config = JSON.parse(await readFile(join(stateDirectory, 'config.json'), 'utf8'));
const codexExecutable = await resolveCodexExecutable(config);
const credentials = JSON.parse(await readFile(join(stateDirectory, 'credentials.json'), 'utf8'));
const telegram = new Telegram(credentials.token);
const activity = new TelegramActivity(telegram);
const statePath = join(stateDirectory, 'state.json');
let state;
try { state = JSON.parse(await readFile(statePath, 'utf8')); }
catch (error) {
  if (error.code !== 'ENOENT') throw error;
  state = { offset: 0, pairingCode: randomBytes(24).toString('base64url'), owner: null, threadId: null };
}
state.pendingPrompts ??= [];
state.schedules ??= [];
applyPermissionDefault(state, config);
let saving = Promise.resolve();
function save() {
  const snapshot = JSON.stringify(state, null, 2) + '\n';
  saving = saving.catch(() => {}).then(async () => {
    await writeFile(statePath + '.tmp', snapshot);
    await rename(statePath + '.tmp', statePath);
  });
  return saving;
}
// Exclusive lock prevents two pollers from consuming the same Telegram updates.
const lockPath = join(stateDirectory, 'bridge.lock');
try { const lock = await open(lockPath, 'wx'); await lock.writeFile(String(process.pid)); await lock.close(); }
catch (error) {
  if (error.code !== 'EEXIST') throw error;
  const pid = Number(await readFile(lockPath, 'utf8'));
  let alive = false;
  try { process.kill(pid, 0); alive = true; } catch { /* Previous process stopped. */ }
  if (alive) throw new Error('The bridge is already running.');
  await unlink(lockPath);
  const lock = await open(lockPath, 'wx'); await lock.writeFile(String(process.pid)); await lock.close();
}
await save();
const inbox = await TelegramInbox.open(join(stateDirectory, 'telegram-inbox.json'), state.offset);

if (process.env.TELEGRAM_BRIDGE_HANDOFF_FILE) {
  try {
    if (!/^\d+$/.test(String(state.owner ?? ''))) throw new Error('No paired account is available.');
    if (state.pendingPrompts.length || inbox.updates.length || state.schedules.length) {
      throw new Error('The bridge still has queued or scheduled work.');
    }
    await writeFile(process.env.TELEGRAM_BRIDGE_HANDOFF_FILE, JSON.stringify({
      owner: state.owner, offset: inbox.offset, settings: state.settings,
      usageReports: state.usageReports, taskTimingHistory: state.taskTimingHistory,
    }), { flag: 'wx', mode: 0o600 });
  } finally {
    await unlink(lockPath).catch(() => {});
  }
  process.exit(0);
}

let codex;
let busy = false;
let activeTurn;
let taskModel;
let activeReplyTo;
let quietCheck;
let audioWork;
let scheduleTimer;
let activityTimer;
let receivingPrompt = false;
let taskProgress;
let currentJob;
let queueEdit;
let steeringReply;
let stopping = false;
let work = Promise.resolve();
function serialize(operation) {
  const result = work.then(operation);
  work = result.catch(() => {});
  return result;
}
const approvals = new Map();
const runningActions = {
  commandExecution: ['Running a command', 'Command ended'],
  fileChange: ['Editing files', 'File edit ended'],
  webSearch: ['Searching the web', 'Web search ended'],
  mcpToolCall: ['Using a connected tool', 'Connected tool call ended'],
  dynamicToolCall: ['Using a tool', 'Tool call ended'],
  imageGeneration: ['Generating an image', 'Image generation ended'],
};
const finishedPhases = { completed: 'Completed', interrupted: 'Stopped', failed: 'Failed' };

function queueLength() {
  return state.pendingPrompts.length - Number(Boolean(currentJob?.inQueue));
}

function jobSnapshot() {
  if (!currentJob) return undefined;
  const phase = approvals.size ? 'Waiting for approval'
    : questions.active ? 'Waiting for an answer' : currentJob.phase;
  const now = Date.now();
  trackTaskWait(currentJob, approvals.size > 0 || questions.active, now);
  return { ...currentJob, phase, quota: usage.liveQuota(),
    timing: estimateTaskTiming(state.taskTimingHistory, currentJob, now),
    taskQuota: usage.currentTaskQuota(currentJob.mixedModels ? undefined : currentJob.model, currentJob.serviceTier),
    taskTokens: usage.currentTokens()?.totalTokens,
  };
}

function publishActivity(atReceipt = false) {
  if (stopping || !state.owner) return;
  const snapshot = jobSnapshot();
  statusPanel.tick(currentJob, snapshot, queueLength(), activeTurn);
  if (taskProgress && snapshot) {
    const roundedTime = snapshot.startedAt + Math.floor((Date.now() - snapshot.startedAt) / 12_000) * 12_000;
    taskProgress.text = formatTaskStatus(snapshot, queueLength(), roundedTime);
  }
  if (atReceipt || receivingPrompt || audioWork || taskProgress) {
    void activity.pulse(state.owner, statusPanel.isShowing(currentJob) ? undefined : taskProgress);
  }
}

function endTaskProgress() {
  taskProgress?.controller.abort();
  taskProgress = undefined;
}

function finishTask(phase) {
  endTaskProgress();
  if (!currentJob) return;
  const completion = { ...jobSnapshot(), phase, finishedAt: Date.now() };
  void statusPanel.finish(currentJob).catch(() => console.error('Could not remove the live task card.'));
  currentJob = undefined;
  return completion;
}

function replyTo(message) {
  return { reply_parameters: { message_id: message.message_id, allow_sending_without_reply: true } };
}

let outgoing = Promise.resolve();
function send(text, extra = {}) {
  if (!state.owner) return Promise.resolve();
  const options = extra.reply_parameters || !activeReplyTo
    ? extra
    : { ...extra, reply_parameters: { message_id: activeReplyTo, allow_sending_without_reply: true } };
  outgoing = outgoing.catch(() => {}).then(async () => {
    const ids = await telegram.send(state.owner, text, options);
    if (ids.length) state.latestBotMessageId = ids.at(-1);
    return ids;
  });
  return outgoing;
}

const questions = new Questions(send);
const statusPanel = new TaskStatusPanel({
  send, edit: message => telegram.call('editMessageText', { chat_id: state.owner, ...message }),
  remove: messageId => telegram.call('deleteMessage', { chat_id: state.owner, message_id: messageId }),
});
const settings = new Settings({ state, save, send, isBusy: () => busy, getClient: async () => { await connect(); return codex; } });
const usage = new Usage({ state, save, send, isBusy: () => busy, getClient: async () => { await connect(); return codex; }, timeZone: config.timeZone || 'Europe/Berlin' });
const threads = new Threads({ state, send, getClient: async () => { await connect(); return codex; }, isBusy: () => busy || state.pendingPrompts.length > 0, select: switchThread, setMode: changePermission, workspace: config.workspace });
await save();

function attach(client) {
  client.on('disconnected', () => {
    if (client !== codex) return;
    if (!stopping) void send('Codex disconnected. Please restart the bridge on your PC.');
    usage.cancelMeasurement();
    if (busy) finishTask('Disconnected');
    for (const approval of approvals.values()) clearTimeout(approval.timer);
    approvals.clear();
    questions.clear();
    busy = false; activeTurn = undefined; quietCheck = undefined; codex = null;
  });
  client.on('notification', message => {
    if (client !== codex) return;
    const params = message.params || {};
    if (params.threadId && params.threadId !== state.threadId) return;
    usage.event(message);
    if (message.method === 'turn/started') {
      activeTurn = params.turn?.id;
      if (currentJob) {
        currentJob.phase = 'Running';
        recordTaskActivity(currentJob, 'Codex started');
      }
    }
    if (message.method === 'model/rerouted') {
      if (currentJob) {
        if (currentJob.model !== params.toModel && usage.currentTokens()?.totalTokens > 0) currentJob.mixedModels = true;
        currentJob.model = params.toModel;
      }
      if (!quietCheck) void send(`Codex routed this task from ${params.fromModel} to ${params.toModel}.`);
    }
    const item = params.item;
    if (currentJob && item && Object.hasOwn(runningActions, item.type)) {
      const [started, ended] = runningActions[item.type];
      if (message.method === 'item/started') {
        currentJob.usedTools = true;
        recordTaskActivity(currentJob, started);
      }
      if (message.method === 'item/completed') {
        recordTaskActivity(currentJob, ended);
      }
    }
    if (message.method === 'item/completed' && params.item?.type === 'agentMessage') {
      const { text, phase } = params.item;
      if (quietCheck) quietCheck.reply = text;
      else if (phase === 'commentary') {
        const progress = text.trim();
        if (currentJob && progress && !/^(?:got it|received|understood)[.!]*$/i.test(progress)) {
          recordTaskActivity(currentJob, progress);
        }
      } else {
        if (phase === 'final_answer') endTaskProgress();
        const previousReply = currentJob ? currentJob.finalReply : text;
        if (currentJob) currentJob.finalReply = text;
        if (previousReply) void send(previousReply).catch(() => console.error('Could not deliver a Codex message.'));
      }
    }
    if (message.method === 'turn/completed') {
      const check = quietCheck;
      quietCheck = undefined;
      activeTurn = undefined;
      const completion = finishTask(finishedPhases[params.turn?.status] || 'Finished');
      for (const approval of approvals.values()) clearTimeout(approval.timer);
      approvals.clear();
      questions.clear();
      const notice = params.turn?.status === 'failed'
        ? 'Codex could not finish this request. Check the local Codex app for account or service errors.'
        : params.turn?.status === 'interrupted' ? 'Stopped the current task.' : '';
      const alert = check?.reply?.trim();
      if (params.turn?.status === 'completed' && alert && alert !== noAlert) {
        void send(alert).catch(() => console.error('Could not deliver a scheduled alert.'));
      }
      void serialize(async () => {
        if (!check) recordTaskDuration(state, completion);
        let delivery;
        const deliverFinal = taskQuota => {
          const heading = completion && formatTaskHeading({
            ...completion, taskQuota: taskQuota === undefined ? completion.taskQuota : taskQuota,
          });
          const text = [completion?.finalReply?.trimEnd(), notice, !check && heading].filter(Boolean).join('\n\n');
          const reply = completion?.replyToMessageId ? replyTo({ message_id: completion.replyToMessageId }) : undefined;
          return delivery ??= text ? send(text, reply) : Promise.resolve();
        };
        try {
          await usage.finish(params, {
            notify: !check, model: completion?.model ?? taskModel,
            tier: completion?.serviceTier, mixedModels: completion?.mixedModels,
            estimatedCost: estimateModelCost(taskModel, usage.currentTokens()),
            onQuota: deliverFinal,
          });
        }
        catch { console.error('Could not deliver the prompt usage summary.'); }
        await deliverFinal().catch(() => console.error('Could not deliver the final task reply.'));
        busy = false;
        activeReplyTo = undefined;
        await startNextPrompt();
      }).catch(() => console.error('Could not advance the prompt queue.'));
    }
  });
  client.on('request', message => {
    if (client !== codex) { client.reject(message.id); return; }
    if (message.method === 'item/tool/requestUserInput') {
      if (quietCheck || message.params.threadId !== state.threadId) client.reply(message.id, { answers: {} });
      else {
        recordTaskActivity(currentJob, 'Waiting for your answer');
        void questions.ask(client, message).catch(() => console.error('Could not show a Codex question.'));
      }
      return;
    }
    const supported = ['item/commandExecution/requestApproval', 'item/fileChange/requestApproval'];
    if (!supported.includes(message.method)) {
      client.reject(message.id);
      void send('Codex requested an interaction this bridge cannot display. Please continue that task in Codex on your PC.');
      return;
    }
    const key = randomBytes(8).toString('hex');
    const detail = JSON.stringify(message.params, null, 2);
    if (detail.length > 3400) {
      client.reply(message.id, { decision: 'decline' });
      void send('An approval was too large to review in Telegram and was declined. Please review this task on your PC.');
      return;
    }
    const timer = setTimeout(() => {
      approvals.delete(key);
      client.reply(message.id, { decision: 'decline' });
      void send('Approval expired after 5 minutes.');
    }, 300_000);
    approvals.set(key, { id: message.id, client, timer });
    recordTaskActivity(currentJob, 'Waiting for approval');
    void send(`Codex requests approval:\n${detail}`, {
      reply_markup: { inline_keyboard: [[
        { text: 'Allow once', style: 'primary', callback_data: `allow:${key}` },
        { text: 'Deny', callback_data: `deny:${key}` },
      ]] },
    }).catch(() => { clearTimeout(timer); approvals.delete(key); client.reply(message.id, { decision: 'decline' }); });
  });
}

async function connect(target = state.threadId, mode = permissionFor(state, target)) {
  if (codex && target === state.threadId && mode === permissionFor(state, target)) return;
  const client = new Codex(codexExecutable, config.workspace);
  attach(client);
  try {
    await client.initialize();
    const params = {
      cwd: config.workspace, ...modeParams(mode),
      developerInstructions: [
        'You are accessed through a private Telegram bridge. Keep replies concise. Work only on the configured project unless the user explicitly requests another location. Never read or disclose the bridge credentials or other authentication files. Do not send messages to other people without an explicit instruction. This is a separate conversation from VS Code; do not claim to share its live history.',
        'Work on one task at a time. New user requests wait in the persistent queue and run in order after the current task. Use commentary for concrete progress or blockers, then send a concise final reply. Make reasonable reversible decisions, ask only when genuinely blocked, and verify the result.',
        'Complete tasks directly without delegating to subagents.',
        'When a decision needs the user and there are clear choices, use the native request_user_input tool so the Telegram bridge can show tap-to-answer buttons. Keep option labels short. Never request credentials in Telegram.',
        'Use Telegram Markdown to make replies scannable. Use short headings for multi-part answers, bold for key facts, italics for emphasis, block quotes for quotations, and fenced blocks for code. Use spoilers when the reader should choose to reveal something. Use color emoji only for meaningful states or actions.',
        `When the user asks for a Telegram reminder, scheduled task, or recurring check, use the local bridge scheduler at "${join(directory, 'schedule.mjs')}". Run it with node and arguments: kind (reminder, prompt, or check), ISO date and time with UTC offset, message or prompt, optional repeat interval in minutes. Use check for a conditional alert and include the notification condition in its prompt. The job notifies only the paired Telegram chat. Use the scheduler only when asked to schedule something and report the schedule ID.`,
      ].join('\n'),
    };
    const result = target
      ? await client.call('thread/resume', { ...params, threadId: target, excludeTurns: true })
      : await client.call('thread/start', params);
    verifyMode(result, mode);
    await settings.initialize(result);
    const oldId = state.threadId;
    const oldPermissions = state.threadPermissions;
    const oldUnstarted = state.unstartedThreadId;
    state.threadId = result.thread.id;
    if (!target) state.unstartedThreadId = state.threadId;
    state.threadPermissions = { ...oldPermissions, [state.threadId]: mode };
    try { await save(); } catch (error) { state.threadId = oldId; state.threadPermissions = oldPermissions; state.unstartedThreadId = oldUnstarted; throw error; }
    const previous = codex;
    codex = client;
    if (previous) { previous.removeAllListeners(); previous.close(); }
  } catch (error) { client.close(); throw error; }
}

async function switchThread(id) {
  if (id === state.threadId) { await send('This thread is already selected.'); return; }
  await connect(id, permissionFor(state, id));
  await send(`Thread selected. Permissions: ${MODES[state.threadPermissions[id]].label}. Send your next task.`);
}
async function changePermission(mode) {
  if (!state.threadId) {
    const previous = state.pendingPermission;
    state.pendingPermission = mode;
    try { await save(); } catch (error) { state.pendingPermission = previous; throw error; }
    await send(`New conversation permissions set to ${MODES[mode].label}.`);
    return;
  }
  const target = state.unstartedThreadId === state.threadId ? null : state.threadId;
  await connect(target, mode);
  await send(`Thread permissions set to ${MODES[mode].label}.`);
}

async function stopCurrentTask() {
  if (!busy || !codex || !activeTurn) {
    await send('No active task to stop.');
    return;
  }
  await codex.call('turn/interrupt', { threadId: state.threadId, turnId: activeTurn });
}

function pendingStart() { return Number(Boolean(currentJob?.inQueue)); }

function queuedIndex(match) { return state.pendingPrompts.findIndex((item, index) => index >= pendingStart() && match(item)); }

function isQueueEditReply(message) {
  return Boolean(queueEdit?.messageId && message?.text?.trim()
    && !message.text.trimStart().startsWith('/') && message.reply_to_message?.message_id === queueEdit.messageId);
}

function isSteeringReply(message) {
  return Boolean(steeringReply?.messageId && message?.text?.trim()
    && !message.text.trimStart().startsWith('/') && message.reply_to_message?.message_id === steeringReply.messageId);
}

function showActiveTask(job, pending) {
  if (pending.quiet || statusPanel.isShowing(job)) return;
  void statusPanel.show(job, jobSnapshot(), queueLength(), activeTurn)
    .catch(() => console.error('Could not show the active task message.'));
}

async function showQueue() {
  const previous = state.pendingPrompts;
  if (previous.slice(pendingStart()).some(item => !item.queueId)) {
    state.pendingPrompts = previous.map((item, index) => index >= pendingStart() && !item.queueId ? queueItem(item) : item);
    try { await save(); }
    catch (error) { state.pendingPrompts = previous; throw error; }
  }
  const cards = formatQueue(state.pendingPrompts.slice(pendingStart()));
  if (!cards.length) { await send('**Queue**\nNo tasks waiting.'); return; }
  for (const { text, reply_markup } of cards) await send(text, { reply_markup });
}

async function removeQueued(index) {
  const [removed] = state.pendingPrompts.splice(index, 1);
  try { await save(); }
  catch (error) { state.pendingPrompts.splice(index, 0, removed); throw error; }
}

async function queueCallback(data) {
  if (!data?.startsWith('queue:')) return false;
  const [, action, id] = data.split(':');
  if (action === 'show') { await showQueue(); return true; }
  if (!id) return true;
  const index = queuedIndex(item => item.queueId === id);
  if (index < 0) { await send('That task is no longer waiting in the queue.'); return true; }
  if (action === 'cancel') {
    await removeQueued(index);
    await send('**Queued task cancelled.**');
    await startNextPrompt();
  } else if (action === 'edit') {
    const item = state.pendingPrompts[index];
    const field = item.audio || item.attachment ? 'caption' : 'task text';
    const [messageId] = await send(`Reply with the new ${field}.`, { reply_markup: { force_reply: true } }) ?? [];
    if (messageId) queueEdit = { queueId: id, messageId };
  }
  return true;
}

async function editQueuedReply(message, id) {
  const index = queuedIndex(item => item.queueId === id);
  if (index < 0) {
    queueEdit = undefined;
    await send('That task is no longer waiting in the queue.', replyTo(message));
    return;
  }
  const previous = state.pendingPrompts[index];
  state.pendingPrompts[index] = updateQueueText(previous, message.text);
  try { await save(); }
  catch (error) { state.pendingPrompts[index] = previous; throw error; }
  queueEdit = undefined;
  await send('**Queued task updated.**', replyTo(message));
}

async function steerCurrentTask(update, text) {
  const { message, steerTarget } = update;
  const reply = replyTo(message);
  if (!text) { await send('Use `/steer` followed by your instruction.', reply); return; }
  if (!steerTarget) { await send('There was no active Codex turn to steer. Use `/status` to check what’s running.', reply); return; }
  if (steerTarget.threadId !== state.threadId || steerTarget.turnId !== activeTurn || !codex) {
    await send('The task you tried to steer is no longer active. Use `/status` to check what’s running.', reply);
    return;
  }
  let feedback;
  try {
    const accepted = await steerTurn(codex, steerTarget, withReplyContext(text, replyContext(message)),
      `telegram:${message.chat.id}:${message.message_id}`);
    feedback = accepted ? '🟢 **Steering sent** · Active task' : '🟡 **Steering unconfirmed** · Check `/status`.';
  } catch {
    feedback = steerTarget.turnId === activeTurn
      ? '🟡 **Steering unconfirmed** · Check `/status` before retrying.'
      : '⚪ **Task ended** · Steering was unconfirmed.';
  }
  await send(feedback, reply);
}

async function handle(update) {
  const callback = update.callback_query;
  if (callback) {
    const owner = isOwner({ from: callback.from, chat: callback.message?.chat }, state.owner);
    if (!owner) return;
    if (callback.data === 'task:activity') {
      if (!await statusPanel.showHistory(callback.message.message_id)) {
        await send('Activity for that task is no longer available.');
      }
      return;
    }
    if (await queueCallback(callback.data)) return;
    if (await questions.button(callback.data)) return;
    if (callback.data?.startsWith('task:steer:')) {
      const turnId = callback.data.slice(11);
      if (turnId !== activeTurn || !busy) { await send('That task has already ended.'); return; }
      const target = { turnId, threadId: state.threadId };
      const [messageId] = await send('Reply with what you want to change in the active task.', { reply_markup: { force_reply: true } }) ?? [];
      if (messageId) steeringReply = { target, messageId };
      return;
    }
    if (callback.data?.startsWith('task:stop:')) {
      if (callback.data.slice(10) !== activeTurn || !busy) { await send('That Stop button is no longer active.'); return; }
      await stopCurrentTask();
      return;
    }
    if (await threads.callback(callback.data)) return;
    if (await usage.callback(callback.data)) return;
    if (await settings.callback(callback.data)) return;
    const [decision, key] = (callback.data || '').split(':');
    const approval = approvals.get(key);
    if (!approval || !['allow', 'deny'].includes(decision)) return;
    clearTimeout(approval.timer); approvals.delete(key);
    approval.client.reply(approval.id, { decision: decision === 'allow' ? 'accept' : 'decline' });
    await send(decision === 'allow' ? 'Approved once.' : 'Declined.');
    return;
  }
  const message = update.message;
  if (!message || message.chat?.type !== 'private') return;
  const text = (message.text || '').trim();
  if (!state.owner) {
    const candidate = text.startsWith('/start ') ? text.slice(7).trim() : '';
    const actual = Buffer.from(candidate);
    const expected = Buffer.from(state.pairingCode);
    if (actual.length !== expected.length || !timingSafeEqual(actual, expected)) return;
    if (message.from?.is_bot || String(message.chat.id) !== String(message.from?.id)) return;
    state.owner = String(message.from.id); state.pairingCode = '';
    await save();
    await send('Connected. Only this Telegram account can use the bot. Send a task, or use `/status`, `/steer <message>`, `/stop`, `/model`, `/limits`, `/permission` or `/new`.');
    return;
  }
  if (!isOwner(message, state.owner)) return;
  if (!text) { await send('Send a message or attach a file up to 20 MB.'); return; }
  const steering = update.autoSteer ? text : steerText(text);
  if (steering !== null) { await steerCurrentTask(update, steering); return; }
  if (/^\/status(?:@[\w]+)?$/i.test(text)) {
    await statusPanel.show(currentJob, jobSnapshot(), queueLength(), activeTurn, replyTo(message));
    return;
  }
  if (text === '/stop') { await stopCurrentTask(); return; }
  if (text === '/agents') {
    await send('Subagent delegation is disabled for this bridge.');
    return;
  }
  if (text === '/schedules') {
    await send(formatSchedules(state.schedules, config.timeZone || 'Europe/Berlin'));
    return;
  }
  if (text.startsWith('/unschedule ')) {
    const id = text.slice('/unschedule '.length).trim();
    const previous = state.schedules;
    state.schedules = previous.filter(job => job.id !== id);
    if (state.schedules.length === previous.length) { await send('No upcoming schedule matched that ID.'); return; }
    try { await save(); }
    catch (error) { state.schedules = previous; throw error; }
    await send('Cancelled future runs of that schedule.');
    return;
  }
  if (text === '/permission') { try { await threads.permissions(); } catch { await send('Could not load thread permissions. Check the Codex connection.'); } return; }
  if (text === '/model') { await settings.command(text); return; }
  if (text === '/limits') { await usage.command(text); return; }
  if (text.startsWith('/') && text !== '/new') { await send('Commands include `/status`, `/steer <message>`, `/stop`, `/model`, `/limits`, `/permission`, `/new`, `/schedules` and `/unschedule`.'); return; }
  if (text === '/new') {
    if (busy || state.pendingPrompts.length) { await send('Wait for the current and queued prompts before starting a new conversation.'); return; }
    const previous = codex; codex = null;
    if (previous) { previous.removeAllListeners(); previous.close(); }
    state.threadId = null; state.unstartedThreadId = null; delete state.pendingPermission; await save();
    await send('Started a fresh conversation. Send your next task.'); return;
  }
}

async function prepareMedia(pending) {
  const controller = new AbortController();
  audioWork = controller;
  publishActivity();
  let transcript;
  let problem;
  try {
    transcript = pending.audio
      ? await transcribeAudio(telegram, pending, controller.signal)
      : attachmentTask(pending, await saveAttachment(telegram, pending, config.workspace, controller.signal));
  } catch (error) {
    problem = error.message === 'No speech was detected in the audio.' || error.message.includes('20 MB')
      ? error.message
      : pending.audio
        ? 'Could not transcribe the audio. Try sending it again as a voice note or audio file.'
        : 'Could not download the attachment. Try sending it again as a file.';
  }
  if (stopping) return;
  await serialize(async () => {
    audioWork = undefined;
    if (stopping || state.pendingPrompts[0] !== pending) return;
    const prepared = transcript && withReplyContext(transcript, pending.replyContext);
    const { audio, attachment, caption, ...metadata } = pending;
    const queued = prepared && { ...metadata, text: prepared };
    state.pendingPrompts.splice(0, 1, ...(queued ? [queued] : []));
    currentJob.inQueue = Boolean(queued);
    try { await save(); }
    catch (error) {
      state.pendingPrompts.splice(0, queued ? 1 : 0, pending);
      currentJob.inQueue = true;
      throw error;
    }
    if (!queued) finishTask('Failed');
    if (problem) {
      const reply = pending.replyToMessageId && { message_id: pending.replyToMessageId, allow_sending_without_reply: true };
      await send(problem, { reply_parameters: reply }).catch(() => {});
    }
    await startNextPrompt();
  });
}

async function startNextPrompt() {
  if (busy || audioWork || stopping || !state.pendingPrompts.length) return;
  const pending = state.pendingPrompts[0];
  currentJob ??= {
    startedAt: Date.now(), summary: taskSummary(pending), replyToMessageId: pending.replyToMessageId, inQueue: true,
    hasMedia: Boolean(pending.audio || pending.attachment),
  };
  const job = currentJob;
  if (pending.audio || pending.attachment) {
    job.phase = pending.audio ? 'Transcribing audio' : 'Downloading attachment';
    recordTaskActivity(job, job.phase);
    showActiveTask(job, pending);
    void prepareMedia(pending).catch(() => console.error('Could not advance the attachment queue.'));
    return;
  }
  busy = true;
  job.phase = 'Connecting to Codex';
  recordTaskActivity(job, job.phase);
  activeReplyTo = typeof pending === 'object' ? pending.replyToMessageId : undefined;
  taskModel = undefined;
  const startedMs = job.startedAt;
  if (!pending.quiet) {
    const controller = new AbortController();
    taskProgress = { id: randomInt(1, 2 ** 31), startedAt: startedMs, controller, signal: controller.signal };
    publishActivity();
    showActiveTask(job, pending);
  }
  try {
    try { await connect(); }
    catch (error) {
      if (!state.threadId || !/already has an active writer/i.test(error.message)) throw error;
      const mode = permissionFor(state);
      await connect(null, mode);
      console.log('Opened a Telegram thread because the previous thread already has an active writer.');
    }
    await usage.begin(state.threadId, startedMs);
    if (state.unstartedThreadId === state.threadId) { state.unstartedThreadId = null; await save(); }
  } catch {
    usage.cancelMeasurement();
    job.inQueue = false;
    finishTask('Could not connect');
    busy = false;
    await send('Could not connect to Codex. Your prompts are still queued. Send another prompt to retry after reconnecting.');
    activeReplyTo = undefined;
    return;
  }
  state.pendingPrompts.shift();
  job.inQueue = false;
  try { await save(); }
  catch (error) {
    state.pendingPrompts.unshift(pending);
    usage.cancelMeasurement();
    finishTask('Could not start');
    busy = false;
    activeReplyTo = undefined;
    throw error;
  }
  quietCheck = pending.quiet ? {} : undefined;
  try {
    const text = typeof pending === 'string' ? pending : pending.text;
    const modelSettings = settings.turnParams();
    taskModel = modelSettings.model;
    job.model = modelSettings.model;
    job.effort = modelSettings.effort;
    job.serviceTier = modelSettings.serviceTierForTurn;
    job.phase = 'Starting Codex';
    const result = await codex.call('turn/start', { threadId: state.threadId, input: [{ type: 'text', text }], ...modelSettings });
    if (currentJob === job && busy) {
      activeTurn = result.turn.id;
      job.phase = 'Running';
    }
  } catch {
    usage.cancelMeasurement();
    quietCheck = undefined;
    finishTask('Could not start');
    busy = false; activeTurn = undefined;
    await send('Could not start the prompt. Send it again to retry. Other pending prompts are still queued.');
    activeReplyTo = undefined;
  }
}

function incomingTask(message) {
  if (!isOwner(message, state.owner) || questions.matchesReply(message) || isQueueEditReply(message)) return null;
  const text = message.text;
  if (text) return text.trim() && !text.trimStart().startsWith('/') ? { text } : null;
  return audioPrompt(message) ?? attachmentPrompt(message);
}

async function processUpdate(update) {
  if (update.update_id < state.offset) return;
  const message = update.message;
  const task = update.autoSteer || update.queueEditTarget ? null : incomingTask(message);
  const text = task?.text;
  const replyToMessageId = message?.message_id;
  const context = task ? replyContext(message) : '';
  const prompt = task && queueItem(task, {
    ...(text && { text: withReplyContext(text, context) }), replyContext: context, replyToMessageId,
  });

  const previousOffset = state.offset;
  const position = prompt && (busy || audioWork || state.pendingPrompts.length) ? queueLength() + 1 : 0;
  state.offset = update.update_id + 1;
  if (prompt) state.pendingPrompts.push(prompt);
  // Keep the prompt and its processing checkpoint in a single commit.
  try { await save(); }
  catch (error) {
    state.offset = previousOffset;
    if (prompt) state.pendingPrompts.pop();
    throw error;
  }
  if (position) {
    const acknowledgment = position === 1 ? '🔵 **Queued** · Next task' : `🔵 **Queued** · Position ${position}`;
    void send(acknowledgment, replyTo(message)).catch(() => console.error('Could not confirm the Telegram queue position.'));
  }
  try {
    if (isOwner(message, state.owner) && questions.matchesReply(message)) await questions.answer(message.text.trim());
    else if (isOwner(message, state.owner) && update.queueEditTarget) await editQueuedReply(message, update.queueEditTarget);
    else if (prompt) await startNextPrompt();
    else await handle(update);
  } catch { console.error('A Telegram update failed.'); }
}

function allowedUpdate({ message, callback_query: callback }) {
  return isOwner(message ?? { from: callback?.from, chat: callback?.message?.chat }, state.owner);
}

function acknowledgeCallback(update) {
  const callback = update.callback_query;
  if (!callback) return;
  const data = callback.data ?? '';
  const owner = allowedUpdate(update);
  const text = !owner ? 'Access denied'
    : data.startsWith('question:') ? 'Choice received'
      : data.startsWith('task:steer:') ? 'Steer selected'
        : data.startsWith('task:stop:') ? 'Stop requested' : 'Button received';
  void telegram.call('answerCallbackQuery', { callback_query_id: callback.id, text }).catch(() => {});
}

let drainingInbox = false;
async function drainInbox() {
  if (drainingInbox || stopping) return;
  drainingInbox = true;
  try {
    while (!stopping && inbox.first()) {
      const update = inbox.first();
      receivingPrompt = Boolean(incomingTask(update.message));
      try { await serialize(() => processUpdate(update)); }
      finally { receivingPrompt = false; }
      await inbox.remove(update.update_id);
    }
  } catch { console.error('Could not deliver a queued Telegram update. Retrying.'); }
  finally { drainingInbox = false; }
}

async function shutdown() {
  if (stopping) return;
  stopping = true;
  clearInterval(scheduleTimer);
  clearInterval(activityTimer);
  finishTask('Bridge stopped');
  questions.clear();
  audioWork?.abort();
  for (const approval of approvals.values()) clearTimeout(approval.timer);
  codex?.close();
  await save();
  await unlink(lockPath).catch(() => {});
  process.exit(0);
}
process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);
process.on('uncaughtException', async () => { console.error('Bridge stopped after an unexpected error.'); await shutdown(); });

try {
  const me = await telegram.call('getMe');
  const expectedBot = process.env.TELEGRAM_BRIDGE_EXPECTED_BOT;
  if (expectedBot && me.username?.toLowerCase() !== expectedBot.toLowerCase()) {
    throw new Error('The configured credentials belong to a different Telegram bot.');
  }
  await writeFile(join(stateDirectory, 'bot.json'), JSON.stringify({ username: me.username }) + '\n');
  const webhook = await telegram.call('getWebhookInfo');
  if (webhook.url) throw new Error('This bot already has a webhook. Use a dedicated bot for this bridge.');
  await telegram.call('setMyCommands', { commands: [
    { command: 'status', description: 'Show live task status and elapsed time' },
    { command: 'steer', description: 'Send a correction to the current task' },
    { command: 'stop', description: 'Stop the current task' },
    { command: 'model', description: 'Choose model and reasoning effort' },
    { command: 'limits', description: 'View limits and review a reset' },
    { command: 'permission', description: 'Set current thread permissions' },
    { command: 'new', description: 'Start a new conversation' },
    { command: 'schedules', description: 'List scheduled reminders and tasks' },
  ] });
  if (process.env.TELEGRAM_BRIDGE_CLOUD_STARTUP_CHECK === '1') {
    const notified = join(stateDirectory, 'cloud-start-notified');
    let firstStart;
    try { await readFile(notified); }
    catch (error) { if (error.code !== 'ENOENT') throw error; firstStart = true; }
    if (firstStart) {
      if (!state.owner) throw new Error('No paired account is configured for the cloud bridge.');
      await connect();
      await send('The Telegram bridge is now online on Compute Engine. New tasks will run in the cloud workspace.');
      await writeFile(notified, '');
    }
  }
  console.log(`Telegram bridge online: @${me.username}`);
  if (!state.owner) console.log(`Pair your account: https://t.me/${me.username}?start=${state.pairingCode}`);
  activityTimer = setInterval(() => {
    publishActivity();
    if (activeTurn && statusPanel.isShowing(currentJob)) void usage.refreshLiveRates();
    void drainInbox();
  }, 4_000);
  let checkingSchedules = false;
  scheduleTimer = setInterval(() => {
    if (stopping || checkingSchedules || !state.owner) return;
    checkingSchedules = true;
    void serialize(async () => {
      await importSchedules(state, save);
      if (await dispatchSchedules(state, save, send)) await startNextPrompt();
    }).catch(() => console.error('Could not process scheduled Telegram jobs.'))
      .finally(() => { checkingSchedules = false; });
  }, 5_000);
  void serialize(startNextPrompt).catch(() => console.error('Could not resume the prompt queue.'));
  void drainInbox();
  while (!stopping) {
    try {
      const updates = await telegram.call('getUpdates', {
        offset: Math.max(state.offset, inbox.offset), timeout: 30, allowed_updates: ['message', 'callback_query'],
      });
      if (!state.owner) {
        for (const update of updates) await serialize(() => processUpdate(update));
      } else if (updates.length) {
        if (updates.some(update => incomingTask(update.message))) publishActivity(true);
        const target = activeTurn && { turnId: activeTurn, threadId: state.threadId };
        const checkpoint = updates.map(update => {
          const message = update.message;
          if (isQueueEditReply(message)) return { ...update, queueEditTarget: queueEdit.queueId };
          const answering = questions.matchesReply(message);
          if (!answering && isSteeringReply(message)) return { ...update, steerTarget: steeringReply.target, autoSteer: true };
          return checkpointSteering(update, target, state.latestBotMessageId, me.id, answering,
            statusPanel.messageIdFor(currentJob));
        });
        await inbox.receive(checkpoint, allowedUpdate);
        for (const update of checkpoint) acknowledgeCallback(update);
        void drainInbox();
      }
    } catch { console.error('Telegram unavailable; retrying in 5 seconds.'); await new Promise(resolve => setTimeout(resolve, 5000)); }
  }
} catch (error) { console.error(error.message); await shutdown(); }
