const launcher = 'https://github.com/copilot/app/launch';
const maxUrlLength = 2_048;

export function copilotLaunchUrl(prompt) {
  const appLink = new URL('ghapp://session/new');
  if (prompt !== undefined) {
    if (typeof prompt !== 'string' || !prompt.trim()) throw new TypeError('Prompt must be non-empty text.');
    appLink.searchParams.set('prompt', prompt.trim());
  }

  const url = new URL(launcher);
  url.searchParams.set('open', appLink.toString());
  if (url.href.length > maxUrlLength) {
    throw new RangeError(`Prompt exceeds the ${maxUrlLength}-character GitHub session link limit.`);
  }
  return url.href;
}
