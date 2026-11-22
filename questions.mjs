import { randomBytes } from 'node:crypto';

export class Questions {
  constructor(send) {
    this.send = send;
  }

  get active() { return Boolean(this.pending); }

  async ask(client, { id, params }) {
    const questions = params.questions;
    if (this.pending || !questions?.length || questions.some(question => question.isSecret)) {
      client.reply(id, { answers: {} });
      return;
    }
    const pending = { client, id, questions, index: 0, answers: Object.create(null) };
    this.pending = pending;
    pending.timer = setTimeout(() => {
      if (this.pending !== pending) return;
      this.finish(pending);
      void this.send('The question expired. Send a message if you still want to answer.').catch(() => {});
    }, 600_000);
    await this.show(pending);
  }

  async show(pending) {
    const question = pending.questions[pending.index];
    const options = question.options ?? [];
    const key = randomBytes(8).toString('hex');
    const allowText = question.isOther || !options.length;
    pending.current = { question, options, key, allowText };
    const details = options.filter(option => option.description).map(option => `**${option.label}**\n${option.description}`);
    const text = [`🔹 ${question.question}`, ...details, allowText && 'Reply to this message to type an answer.'].filter(Boolean).join('\n\n');
    const extra = options.length ? { reply_markup: { inline_keyboard: options.map((option, index) => [
      { text: option.label, ...(/\(Recommended\)\s*$/i.test(option.label) && { style: 'primary' }), callback_data: `question:${key}:${index}` },
    ]) } } : { reply_markup: { force_reply: true } };
    try {
      const [messageId] = await this.send(text, extra) ?? [];
      if (this.pending === pending && pending.current?.key === key) pending.current.messageId = messageId;
    } catch {
      if (this.pending === pending) this.finish(pending);
    }
  }

  async button(data) {
    if (!data?.startsWith('question:')) return false;
    const [, key, index] = data.split(':');
    const current = this.pending?.current;
    if (current?.key !== key || !/^\d+$/.test(index ?? '') || !current.options[Number(index)]) {
      await this.send('That choice is no longer active.');
      return true;
    }
    const label = current.options[Number(index)].label;
    await this.answer(label);
    await this.send(`**Selected** · ${label}`);
    return true;
  }

  matchesReply(message) {
    const current = this.pending?.current;
    return Boolean(message?.text?.trim() && current?.allowText && current.messageId
      && message.reply_to_message?.message_id === current.messageId);
  }

  async answer(value) {
    const pending = this.pending;
    if (!pending?.current) return;
    const { question } = pending.current;
    pending.answers[question.id] = { answers: [value] };
    pending.index++;
    if (pending.index === pending.questions.length) this.finish(pending);
    else await this.show(pending);
  }

  finish(pending) {
    this.clear();
    try { pending.client.reply(pending.id, { answers: { ...pending.answers } }); }
    catch { console.error('Could not return the Telegram answer to Codex.'); }
  }

  clear() {
    clearTimeout(this.pending?.timer);
    this.pending = undefined;
  }
}
