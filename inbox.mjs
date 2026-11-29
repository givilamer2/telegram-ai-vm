import { readFile, rename, writeFile } from 'node:fs/promises';

export class TelegramInbox {
  constructor(path, offset, updates) {
    this.path = path;
    this.offset = offset;
    this.updates = updates;
  }

  pendingWrite = Promise.resolve();

  static async open(path, processedOffset) {
    try {
      const { offset, updates } = JSON.parse(await readFile(path, 'utf8'));
      return new TelegramInbox(path, Math.max(offset, processedOffset), updates.filter(update => update.update_id >= processedOffset));
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
      return new TelegramInbox(path, processedOffset, []);
    }
  }

  async commit(change) {
    const writing = this.pendingWrite.then(async () => {
      const next = change();
      if (!next) return;
      const temporary = `${this.path}.tmp`;
      await writeFile(temporary, JSON.stringify(next) + '\n');
      await rename(temporary, this.path);
      this.offset = next.offset;
      this.updates = next.updates;
    });
    this.pendingWrite = writing.catch(() => {});
    return writing;
  }

  receive(updates, keep) {
    return this.commit(() => {
      const incoming = updates.filter(update => update.update_id >= this.offset);
      if (!incoming.length) return;
      return {
        offset: Math.max(...incoming.map(update => update.update_id)) + 1,
        updates: [...this.updates, ...incoming.filter(keep)],
      };
    });
  }

  first() { return this.updates[0]; }

  remove(updateId) {
    return this.commit(() => {
      if (this.first()?.update_id !== updateId) return;
      return { offset: this.offset, updates: this.updates.slice(1) };
    });
  }
}
