export function isOwner(message, owner) {
  return Boolean(owner && message?.chat?.type === 'private' &&
    String(message.from?.id) === String(owner) && String(message.chat.id) === String(owner));
}

export class Telegram {
  constructor(token) {
    this.token = token;
  }

  async call(method, body = {}) {
    let response;
    try {
      response = await fetch(`https://api.telegram.org/bot${this.token}/${method}`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(body),
        signal: AbortSignal.timeout(45_000),
      });
    } catch {
      throw new Error(`Telegram connection failed during ${method}.`);
    }

    let data;
    try {
      data = await response.json();
    } catch {
      throw new Error(`Telegram returned an invalid response for ${method}.`);
    }
    if (!response.ok || !data.ok) {
      throw new Error(`Telegram ${method} failed (${data.error_code ?? response.status}).`);
    }
    return data.result;
  }

  send(chatId, text, extra = {}) {
    return this.call('sendMessage', {
      chat_id: chatId,
      text,
      link_preview_options: { is_disabled: true },
      ...extra,
    });
  }
}
