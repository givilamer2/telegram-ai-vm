import { readFile, writeFile, rename, open, unlink } from 'node:fs/promises';
import { randomBytes, randomInt, timingSafeEqual } from 'node:crypto';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { join, dirname } from 'node:path';
import { Copilot, configuredModels } from './copilot.mjs';
import { Telegram, TelegramActivity, isOwner, replyContext, withReplyContext } from './telegram.mjs';
import { Settings, SETTINGS_COMMANDS } from './settings.mjs';
import { formatReport, Usage } from './usage.mjs';
import { applyPermissionDefault, Threads, MODES, modeParams, permissionFor, verifyMode } from './threads.mjs';
import { dispatchSchedules, formatSchedules, importSchedules, noAlert } from './schedule.mjs';
import { audioPrompt, transcribeAudio } from './audio.mjs';
import { attachmentPrompt, attachmentTask, saveAttachment } from './attachment.mjs';
import { TelegramInbox } from './inbox.mjs';
import { Questions } from './questions.mjs';
import { checkpointSteering, formatTaskHeading, formatTaskStatus, recordTaskActivity, steerText, steerTurn, taskSummary, TaskStatusPanel } from './task-status.mjs';
import { formatQueue, queueItem, updateQueueText } from './queue.mjs';
import { estimateTaskTiming, recordTaskDuration, trackTaskWait } from './task-timing.mjs';
import { Workspace } from './workspace.mjs';
import { currentBranch, projectName } from './projects.mjs';

const require = createRequire(new URL('./runtime/package.json', import.meta.url));
const { createAttributedPermissionResult, createAttributedResult } = require('@microsoft/copilot-sdk');
const directory = dirname(fileURLToPath(import.meta.url));
const stateDirectory = process.env.TELEGRAM_BRIDGE_STATE_DIR || directory;
const config = JSON.parse(await readFile(join(stateDirectory, 'config.json'), 'utf8'));
const credentials = JSON.parse(await readFile(join(stateDirectory, 'credentials.json'), 'utf8'));
const providerModels = configuredModels(config);
const telegram = new Telegram(credentials.token, process.env.TELEGRAM_BRIDGE_API_BASE || undefined);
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
if (state.backend !== 'copilot-sdk') {
  state.backend = 'copilot-sdk';
  state.threadId = null;
  state.unstartedThreadId = null;
  state.threadPermissions = {};
  state.settings = { model: 'fusion', fusionTier: 'standard' };
  delete state.lastUsage;
  delete state.resetAttempt;
  delete state.quotaCalibrations;
}
state.projectPath ??= config.workspace;
state.branch ??= await currentBranch(state.projectPath).catch(() => '');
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

let runtime;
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
    taskQuota: usage.currentTaskQuota(),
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

async function closeClient(client) {
  if (!client) return;
  client.removeAllListeners();
  try { await client.close(); }
  catch (error) { console.error('Could not clean up the Copilot connection:', error.message); }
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
const settings = new Settings({ state, save, send, isBusy: () => busy, models: providerModels });
const usage = new Usage({ state, save, send, isBusy: () => busy, getClient: async () => { await connect(); return runtime; }, timeZone: config.timeZone || 'Europe/Berlin' });
const threads = new Threads({ state, send, getClient: async () => { await connect(); return runtime; }, isBusy: () => busy || state.pendingPrompts.length > 0, select: switchThread, setMode: changePermission, workspace: () => state.projectPath });
const workspace = new Workspace({
  state, save, send, config,
  isBusy: () => busy || state.pendingPrompts.length > 0,
  selectSession: switchThread,
  listSessions: async path => {
    const client = new Copilot(path, stateDirectory, {
      onPermissionRequest: requestPermission,
      onUserInputRequest: requestUserInput,
    });
    try {
      await client.initialize(settings.turnParams().model);
      return (await client.call('thread/list', { cwd: path })).data;
    } finally {
      await client.close();
    }
  },
  newSession: async () => {
    const previous = runtime; runtime = null;
    await closeClient(previous);
    state.threadId = null; state.unstartedThreadId = null; delete state.pendingPermission; await save();
  },
});
await save();

function clearApprovals() {
  for (const approval of approvals.values()) {
    clearTimeout(approval.timer);
    approval.reject();
  }
  approvals.clear();
}

function humanPermissionDecision(result) {
  return createAttributedPermissionResult(result, {
    source: 'human_response', responseCapability: 'interactive',
    surface: 'sdk', outcome: 'prompted_user',
  });
}

async function requestPermission(request, invocation) {
  if (stopping || quietCheck || invocation.sessionId !== state.threadId || !state.owner) return { kind: 'reject' };
  const key = randomBytes(8).toString('hex');
  const detail = JSON.stringify(request, null, 2);
  if (detail.length > 3400) {
    void send('An approval was too large to review in Telegram and was denied.');
    return { kind: 'reject' };
  }
  return new Promise(resolve => {
    const approval = {
      timer: undefined,
      resolve: result => resolve(humanPermissionDecision(result)),
      reject: () => resolve({ kind: 'reject' }),
    };
    const timer = setTimeout(() => {
      approvals.delete(key);
      approval.reject();
      void send('Approval expired after 5 minutes.');
    }, 300_000);
    approval.timer = timer;
    approvals.set(key, approval);
    recordTaskActivity(currentJob, 'Waiting for approval');
    void send(`Copilot requests approval:\n${detail}`, {
      reply_markup: { inline_keyboard: [[
        { text: 'Allow once', style: 'primary', callback_data: `allow:${key}` },
        { text: 'Deny', callback_data: `deny:${key}` },
      ]] },
    }).catch(() => {
      clearTimeout(timer);
      approvals.delete(key);
      approval.reject();
    });
  });
}

async function requestUserInput(request) {
  if (quietCheck || stopping) return { answer: '', wasFreeform: false };
  recordTaskActivity(currentJob, 'Waiting for your answer');
  const answer = await questions.ask(request);
  if (!answer.answer) return answer;
  return createAttributedResult(answer, {
    source: 'human_response', responseCapability: 'interactive',
    surface: 'sdk', outcome: 'prompted_user',
  });
}

function attach(client) {
  client.on('notification', message => {
    if (client !== runtime) return;
    const { threadId, event } = message.params || {};
    if ((threadId && threadId !== state.threadId) || !event) return;
    usage.event(event);
    if (event.type === 'assistant.turn_start') {
      if (currentJob) {
        currentJob.phase = 'Running';
        recordTaskActivity(currentJob, `${currentJob.model || 'Model'} started`);
      }
    } else if (event.type === 'assistant.intent' && currentJob && event.data.intent) {
      recordTaskActivity(currentJob, event.data.intent);
    } else if (event.type === 'tool.execution_start' && currentJob) {
      currentJob.usedTools = true;
      recordTaskActivity(currentJob, `Using ${event.data.toolName || 'a tool'}`);
    } else if (event.type === 'tool.execution_complete' && currentJob) {
      recordTaskActivity(currentJob, `${event.data.toolName || 'Tool'} finished`);
    } else if (event.type === 'assistant.message' && !event.agentId) {
      const { content, phase } = event.data;
      const text = content?.trim();
      if (text && !event.data.toolRequests?.length
          && !['thinking', 'analysis', 'commentary'].includes(phase)) {
        if (quietCheck) quietCheck.reply = text;
        const previousReply = currentJob?.finalReply;
        if (currentJob) currentJob.finalReply = text;
        if (previousReply !== text) {
          endTaskProgress();
          void send(text).catch(() => console.error('Could not deliver a Copilot message.'));
        }
      } else if (text && currentJob && phase === 'commentary') {
        recordTaskActivity(currentJob, text);
      }
    } else if (event.type === 'session.error') {
      if (currentJob) currentJob.failed = true;
      console.error('The Copilot session reported an error.');
    } else if (event.type === 'session.idle' && busy && client.activeTurnId) {
      const aborted = event.data.aborted;
      const status = currentJob?.failed ? 'failed' : aborted ? 'interrupted' : 'completed';
      const check = quietCheck;
      quietCheck = undefined;
          activeTurn = undefined;
          client.activeTurnId = undefined;
      const completion = finishTask(finishedPhases[status] || 'Finished');
      clearApprovals();
      questions.clear();
      const notice = status === 'failed'
        ? 'Copilot could not finish this request. Check the provider authentication and service status.'
        : status === 'interrupted' ? 'Stopped the current task.' : '';
      const alert = check?.reply?.trim();
      if (status === 'completed' && alert && alert !== noAlert) {
        void send(alert).catch(() => console.error('Could not deliver a scheduled alert.'));
      }
      void serialize(async () => {
        if (!check) recordTaskDuration(state, completion);
        const report = await usage.finish({ status, model: completion?.model ?? taskModel }, { notify: false })
          .catch(() => { console.error('Could not save prompt usage.'); });
        const heading = completion && formatTaskHeading(completion);
        const text = [completion?.finalReply?.trimEnd(), notice, !check && heading].filter(Boolean).join('\n\n');
        const reply = completion?.replyToMessageId ? replyTo({ message_id: completion.replyToMessageId }) : undefined;
        if (text) await send(text, reply).catch(() => console.error('Could not deliver the final task reply.'));
        if (!check && report && state.usageReports) {
          await send(formatReport(report)).catch(() => console.error('Could not deliver the prompt usage summary.'));
        }
        busy = false;
        activeReplyTo = undefined;
        await startNextPrompt();
      }).catch(() => console.error('Could not advance the prompt queue.'));
    }
  });
}

async function connect(target = state.threadId, mode = permissionFor(state, target)) {
  await settings.initialize();
  if (runtime && target === state.threadId && mode === permissionFor(state, target)) return;
  const modelSettings = settings.turnParams();
  const client = new Copilot(state.projectPath, stateDirectory, {
    onPermissionRequest: requestPermission,
    onUserInputRequest: requestUserInput,
  });
  attach(client);
  try {
    await client.initialize(modelSettings.model);
    const params = {
      cwd: state.projectPath, ...modeParams(mode), ...modelSettings,
      configuredModels: providerModels, config,
      ...(!target && { name: `${projectName(state.projectPath)} · Telegram` }),
      developerInstructions: [
        `You are accessed through a private Telegram bridge. Keep replies concise. Work only in the selected project (${state.projectPath}) unless the user explicitly requests another location. Never read or disclose the bridge credentials or other authentication files. Do not send messages to other people without an explicit instruction. This is a separate conversation from VS Code; do not claim to share its live history.`,
        'Work on one task at a time. New user requests wait in the persistent queue and run in order after the current task. Use commentary for concrete progress or blockers, then send a concise final reply. Make reasonable reversible decisions, ask only when genuinely blocked, and verify the result.',
        'Use the configured model provider for inference. Complete tasks directly without delegating to subagents.',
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
    const previous = runtime;
    runtime = client;
    if (previous) await closeClient(previous);
  } catch (error) {
    try { await client.close(); }
    catch (cleanupError) { console.error('Could not clean up the failed Copilot connection:', cleanupError.message); }
    throw error;
  }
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
  if (!busy || !runtime || !activeTurn) {
    await send('No active task to stop.');
    return;
  }
  await runtime.call('turn/interrupt', { threadId: state.threadId, turnId: activeTurn });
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
  if (!steerTarget) { await send('There was no active model turn to steer. Use `/status` to check what’s running.', reply); return; }
  if (steerTarget.threadId !== state.threadId || steerTarget.turnId !== activeTurn || !runtime) {
    await send('The task you tried to steer is no longer active. Use `/status` to check what’s running.', reply);
    return;
  }
  let feedback;
  try {
    const accepted = await steerTurn(runtime, steerTarget, withReplyContext(text, replyContext(message)),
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
    if (await workspace.callback(callback.data)) return;
    if (await usage.callback(callback.data)) return;
    if (await settings.callback(callback.data)) return;
    const [decision, key] = (callback.data || '').split(':');
    const approval = approvals.get(key);
    if (!approval || !['allow', 'deny'].includes(decision)) return;
    clearTimeout(approval.timer); approvals.delete(key);
    approval.resolve({ kind: decision === 'allow' ? 'approve-once' : 'reject' });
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
    await send('Connected. Only this Telegram account can use the bot. Send a task, or use `/workspace`, `/sessions`, `/branches`, `/status`, `/steer <message>`, `/stop`, `/model`, `/usage`, `/limits`, `/permission` or `/new`.');
    return;
  }
  if (!isOwner(message, state.owner)) return;
  if (!text) { await send('Send a message or attach a file up to 20 MB.'); return; }
  if (await workspace.createBranchFromReply(message)) return;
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
  if (text === '/permission') { try { await threads.permissions(); } catch { await send('Could not load thread permissions. Check the model runtime.'); } return; }
  if (/^\/workspace(?:@[\w]+)?$/i.test(text)) { await workspace.show(); return; }
  if (/^\/projects(?:@[\w]+)?$/i.test(text)) { await workspace.show(); return; }
  if (/^\/sessions(?:@[\w]+)?$/i.test(text)) { await workspace.sessions(); return; }
  if (/^\/branches(?:@[\w]+)?$/i.test(text)) { await workspace.branches(); return; }
  if (/^\/link(?:@[\w]+)?$/i.test(text)) { await workspace.link(); return; }
  if (SETTINGS_COMMANDS.has(text.trim().split(/\s+/)[0])) { await settings.command(text); return; }
  if (['/limits', '/quota', '/usage', '/stats'].includes(text.trim().split(/\s+/)[0])) { await usage.command(text); return; }
  if (text.startsWith('/') && text !== '/new') { await send('Commands include `/workspace`, `/sessions`, `/branches`, `/link`, `/status`, `/steer <message>`, `/stop`, `/model`, `/usage`, `/limits`, `/permission`, `/new`, `/schedules` and `/unschedule`.'); return; }
  if (text === '/new') {
    if (busy || state.pendingPrompts.length) { await send('Wait for the current and queued prompts before starting a new conversation.'); return; }
    await workspace.newSession();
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
      : attachmentTask(pending, await saveAttachment(telegram, pending, state.projectPath, controller.signal));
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
  job.phase = 'Connecting to model';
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
    await usage.begin(state.threadId, startedMs, settings.turnParams().model);
    if (state.unstartedThreadId === state.threadId) { state.unstartedThreadId = null; await save(); }
  } catch (error) {
    usage.cancelMeasurement();
    job.inQueue = false;
    finishTask('Could not connect');
    busy = false;
    console.error('Could not connect to the model provider:', error.message);
    const message = /Sign in to GitHub Copilot/.test(error.message)
      ? `${error.message} Your prompts are still queued; send one again after signing in.`
      : 'Could not connect to the configured model provider. Your prompts are still queued. Check its authentication/network access, then send another prompt to retry.';
    await send(message);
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
    job.modelName = modelSettings.model === 'fusion'
      ? 'Copilot Fusion · Standard'
      : providerModels.find(model => model.id === modelSettings.model)?.name;
    job.effort = modelSettings.effort;
    job.fusionTier = modelSettings.fusionTier;
    job.phase = 'Starting model';
    const result = await runtime.call('turn/start', { threadId: state.threadId, input: [{ type: 'text', text }], ...modelSettings });
    if (currentJob === job && busy) {
      activeTurn = result.turn.id;
      job.phase = 'Running';
    }
  } catch (error) {
    usage.cancelMeasurement();
    quietCheck = undefined;
    finishTask('Could not start');
    busy = false; activeTurn = undefined;
    const message = /Sign in to GitHub Copilot/.test(error.message)
      ? `${error.message} Send the task again after signing in.`
      : 'Could not start the prompt. Send it again to retry. Other pending prompts are still queued.';
    await send(message);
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
  clearApprovals();
  await closeClient(runtime);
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
    { command: 'workspace', description: 'Choose a project, session, or branch' },
    { command: 'sessions', description: 'Continue a saved chat session' },
    { command: 'branches', description: 'Switch the project Git branch' },
    { command: 'link', description: 'Open the project in GitHub Copilot' },
    { command: 'status', description: 'Show live task status and elapsed time' },
    { command: 'steer', description: 'Send a correction to the current task' },
    { command: 'stop', description: 'Stop the current task' },
    { command: 'model', description: 'Choose the model provider' },
    { command: 'limits', description: 'View Copilot account quotas' },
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
