import { execFile } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const execute = promisify(execFile);
const directory = dirname(fileURLToPath(import.meta.url));
const stateDirectory = process.env.TELEGRAM_BRIDGE_STATE_DIR || directory;

export function audioPrompt(message) {
  const document = message?.document;
  const file = message?.voice ?? message?.audio ??
    (document?.mime_type?.startsWith('audio/') ? document : undefined);
  if (!file?.file_id) return null;
  return { audio: { fileId: file.file_id, size: file.file_size }, caption: message.caption?.trim() };
}

export async function transcribeAudio(telegram, prompt, signal) {
  const temp = await mkdtemp(join(tmpdir(), 'telegram-ai-bridge-audio-'));
  try {
    const input = join(temp, 'audio');
    await telegram.download(prompt.audio.fileId, input, prompt.audio.size, signal);
    const python = process.platform === 'win32'
      ? join(stateDirectory, '.audio-venv', 'Scripts', 'python.exe')
      : join(stateDirectory, '.audio-venv', 'bin', 'python');
    const { stdout } = await execute(
      python,
      ['-X', 'utf8', join(directory, 'transcribe.py'), input],
      { windowsHide: true, timeout: 300_000, signal },
    );
    const transcript = stdout.trim();
    if (!transcript) throw new Error('No speech was detected in the audio.');
    return prompt.caption ? `${prompt.caption}\n\nAudio transcript:\n${transcript}` : transcript;
  } finally {
    await rm(temp, { recursive: true, force: true });
  }
}
