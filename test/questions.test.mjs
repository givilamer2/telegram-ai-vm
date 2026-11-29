import test from 'node:test';
import assert from 'node:assert/strict';
import { Questions } from '../questions.mjs';

test('a selected question choice is returned instead of the cancellation default', async () => {
  const messages = [];
  const questions = new Questions(async (text, options) => {
    messages.push({ text, options });
    return [12];
  });
  const resultPromise = questions.ask({ question: 'Choose one', choices: ['first', 'second'] });
  await new Promise(resolve => setImmediate(resolve));
  const callback = messages[0].options.reply_markup.inline_keyboard[1][0].callback_data;
  await questions.button(callback);
  assert.deepEqual(await resultPromise, { answer: 'second', wasFreeform: false });
  assert.equal(questions.active, false);
});
