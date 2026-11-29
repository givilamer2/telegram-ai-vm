const launcher = 'https://github.com/copilot/app/launch';
const maxUrlLength = 2_048;

function validRepository(repo) {
  return typeof repo === 'string' && /^[\w.-]+\/[\w.-]+$/.test(repo);
}

export function copilotLaunchUrl(prompt, options = {}) {
  const { repo, branch } = options;
  if (repo !== undefined && !validRepository(repo)) {
    throw new TypeError('Repository must be in owner/repo format.');
  }
  if (branch !== undefined) {
    if (repo === undefined) throw new TypeError('A branch requires a repository.');
    if (typeof branch !== 'string' || !branch.trim() || /[\u0000-\u001f\u007f]/.test(branch)) {
      throw new TypeError('Branch must be non-empty text without control characters.');
    }
  }

  const appLink = new URL(repo ? `ghapp://session/new/${repo}` : 'ghapp://session/new');
  if (branch !== undefined) appLink.searchParams.set('branch', branch.trim());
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
