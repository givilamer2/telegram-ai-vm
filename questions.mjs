import { randomBytes } from 'node:crypto';

export class Questions {
  constructor(send) {
    this.send = send;
  }

  get active() { return Boolean(this.pending); }

  async ask(request) {
    if (this.pending || !request.question?.trim()) return { answer: '', wasFreeform: false };
    if (/\b(password|passphrase|api[ -]?key|access token|credential|secret)\b/i.test(request.question)) {
      await this.send('I cannot collect passwords, API keys, or other credentials in Telegram.');
      return { answer: '', wasFreeform: false };
    }
    const pending = {
      request,
      choices: request.choices ?? [],
      allowFreeform: request.allowFreeform !== false,
    };
    this.pending = pending;
    const result = new Promise(resolve => { pending.resolve = resolve; });
    pending.timer = setTimeout(() => {
      if (this.pending !== pending) return;
      this.finish(pending, { answer: '', wasFreeform: false });
      void this.send('The question expired. Send a message if you still want to answer.').catch(() => {});
    }, 600_000);
    await this.show(pending);
    return result;
  }

  async show(pending, reply = false) {
    const key = randomBytes(8).toString('hex');
    pending.key = key;
    const rows = pending.choices.map((choice, index) => [
      { text: choice, callback_data: `question:${key}:${index}` },
    ]);
    if (pending.allowFreeform && pending.choices.length) {
      rows.push([{ text: 'Type another answer', callback_data: `question:${key}:other` }]);
    }
    const text = `${pending.request.question}${pending.allowFreeform ? '\n\nReply to this message to type an answer.' : ''}`;
    try {
      const [messageId] = await this.send(text, {
        ...(rows.length && { reply_markup: { inline_keyboard: rows } }),
        ...((reply || (!rows.length && pending.allowFreeform)) && { reply_markup: { force_reply: true } }),
      }) ?? [];
      if (this.pending === pending && pending.key === key) pending.messageId = messageId;
    } catch {
      if (this.pending === pending) this.finish(pending, { answer: '', wasFreeform: false });
      console.error('Could not show the model question in Telegram.');
    }
  }

  async button(data) {
    if (!data?.startsWith('question:')) return false;
    const [, key, value] = data.split(':');
    const pending = this.pending;
    if (pending?.key !== key) {
      await this.send('That choice is no longer active.');
      return true;
    }
    if (value === 'other' && pending.allowFreeform) {
      await this.show(pending, true);
    } else if (/^\d+$/.test(value ?? '') && pending.choices[Number(value)] !== undefined) {
      const answer = pending.choices[Number(value)];
      this.finish(pending, { answer, wasFreeform: false });
      await this.send(`**Selected** · ${answer}`);
    } else {
      await this.send('That choice is no longer active.');
    }
    return true;
  }

  matchesReply(message) {
    return Boolean(message?.text?.trim() && this.pending?.allowFreeform && this.pending.messageId
      && message.reply_to_message?.message_id === this.pending.messageId);
  }

  async answer(value) {
    const pending = this.pending;
    if (!pending) return;
    this.finish(pending, { answer: value, wasFreeform: true });
  }

  finish(pending, result) {
    if (this.pending !== pending) return;
    clearTimeout(pending.timer);
    this.pending = undefined;
    pending.resolve?.(result);
  }

  clear() {
    const pending = this.pending;
    if (pending) this.finish(pending, { answer: '', wasFreeform: false });
  }
}
