import { randomBytes } from 'node:crypto';
import { copilotLaunchUrl } from './github-link.mjs';
import {
  checkoutBranch, cloneRepository, createBranch, currentBranch, listGitHubRepos,
  listProjects, projectBranches, projectName, projectRepository, projectRoot,
} from './projects.mjs';

const maxButtons = 8;

export class Workspace {
  actions = new Map();

  constructor({ state, save, send, config, isBusy, selectSession, newSession, listSessions }) {
    Object.assign(this, { state, save, send, config, isBusy, selectSession, newSession, listSessions });
  }

  button(text, action) {
    const now = Date.now();
    for (const [key, value] of this.actions) if (value.expires <= now) this.actions.delete(key);
    if (this.actions.size >= 200) this.actions.delete(this.actions.keys().next().value);
    const key = randomBytes(8).toString('hex');
    this.actions.set(key, { ...action, expires: now + 15 * 60_000 });
    return { text, callback_data: `workspace:${key}` };
  }

  async projects() {
    try { return await listProjects(this.config); }
    catch { return []; }
  }

  async show() {
    const projects = await this.projects();
    const current = this.state.projectPath;
    const rows = projects.map(project => [this.button(
      `${project.path === current ? '✓ ' : ''}${project.name}`,
      { project: project.path },
    )]);
    rows.push([{ text: 'Clone a GitHub repository', callback_data: 'workspace:repos' }]);
    rows.push([{ text: 'Chat sessions', callback_data: 'workspace:sessions' }]);
    rows.push([{ text: 'Git branches', callback_data: 'workspace:branches' }]);
    rows.push([{ text: 'Open in GitHub Copilot app', callback_data: 'workspace:link' }]);
    await this.send([
      '**Workspace**',
      `Project: ${current ? projectName(current) : 'not selected'}`,
      `Branch: ${this.state.branch || 'default'}`,
      `Session: ${this.state.threadId ? this.state.threadId.slice(0, 8) : 'new conversation'}`,
      '',
      projects.length ? 'Choose a project, session, or branch.' : `No Git projects found in ${projectRoot(this.config)}.`,
    ].join('\n'), { reply_markup: { inline_keyboard: rows } });
  }

  async repositories() {
    let repos;
    try { repos = await listGitHubRepos(); }
    catch { await this.send('Could not list GitHub repositories. Check the service account’s `gh auth` login.'); return; }
    if (!repos.length) { await this.send('No GitHub repositories are available to this account.'); return; }
    const rows = repos.slice(0, maxButtons).map(repo => [this.button(
      `${repo.private ? '🔒 ' : ''}${repo.name}`,
      { repo: repo.name },
    )]);
    await this.send('**Clone a GitHub repository**\nChoose a repository to clone into the project root.', {
      reply_markup: { inline_keyboard: rows },
    });
  }

  async clone(repo) {
    if (this.isBusy()) { await this.send('Wait for the current task to finish or stop it before cloning a repository.'); return; }
    const root = projectRoot(this.config);
    try {
      const path = await cloneRepository(repo, root);
      await this.chooseProject(path);
    } catch (error) {
      await this.send(`Could not clone ${repo}: ${error.message}`);
    }
  }

  async chooseProject(path) {
    if (this.isBusy()) { await this.send('Wait for the current task to finish or stop it before changing projects.'); return; }
    const projects = await this.projects();
    const project = projects.find(item => item.path === path);
    if (!project) { await this.send('That project is no longer available. Open /workspace again.'); return; }
    const previous = { projectPath: this.state.projectPath, branch: this.state.branch, repository: this.state.repository, threadId: this.state.threadId };
    this.state.projectPath = project.path;
    this.state.branch = await currentBranch(project.path);
    this.state.repository = await projectRepository(project.path);
    this.state.threadId = null;
    this.state.unstartedThreadId = null;
    try { await this.save(); }
    catch (error) { Object.assign(this.state, previous); throw error; }
    await this.newSession();
    await this.send(`Project selected: **${project.name}** on \`${this.state.branch || 'default'}\`. Send a task or open /workspace to choose a saved session.`);
  }

  async branches() {
    if (!this.state.projectPath) { await this.send('Choose a project first with /workspace.'); return; }
    let branches;
    try { branches = await projectBranches(this.state.projectPath); }
    catch { await this.send('Could not read this project’s Git branches.'); return; }
    if (!branches.length) { await this.send('This project has no local branches.'); return; }
    const rows = branches.slice(0, maxButtons).map(branch => [this.button(
      `${branch === this.state.branch ? '✓ ' : ''}${branch}`,
      { branch },
    )]);
    rows.push([{ text: 'New branch', callback_data: 'workspace:newbranch' }]);
    await this.send(`**Git branches** · ${projectName(this.state.projectPath)}\nCurrent: \`${this.state.branch || 'default'}\``, {
      reply_markup: { inline_keyboard: rows },
    });
  }

  async newBranchPrompt() {
    if (!this.state.projectPath) { await this.send('Choose a project first with /workspace.'); return; }
    const [messageId] = await this.send('Reply with the new branch name.', { reply_markup: { force_reply: true } }) ?? [];
    if (messageId) this.branchReply = { messageId };
  }

  async createBranchFromReply(message) {
    if (!this.branchReply?.messageId || message?.reply_to_message?.message_id !== this.branchReply.messageId) return false;
    this.branchReply = undefined;
    const name = message.text?.trim();
    if (!name) { await this.send('Enter a branch name.'); return true; }
    if (this.isBusy()) { await this.send('Wait for the current task to finish or stop it before creating a branch.'); return true; }
    try {
      await createBranch(this.state.projectPath, name);
      this.state.branch = name;
      this.state.repository = await projectRepository(this.state.projectPath);
      this.state.threadId = null;
      this.state.unstartedThreadId = null;
      await this.save();
      await this.newSession();
      await this.send(`Created and selected branch \`${name}\`.`);
    } catch (error) {
      await this.send(`Could not create the branch: ${error.message}`);
    }
    return true;
  }
  async chooseBranch(branch) {
    if (this.isBusy()) { await this.send('Wait for the current task to finish or stop it before switching branches.'); return; }
    if (!this.state.projectPath) { await this.send('Choose a project first with /workspace.'); return; }
    const previous = { branch: this.state.branch, repository: this.state.repository, threadId: this.state.threadId, unstartedThreadId: this.state.unstartedThreadId };
    try {
      await checkoutBranch(this.state.projectPath, branch);
      this.state.branch = branch;
      this.state.repository = await projectRepository(this.state.projectPath);
      this.state.threadId = null;
      this.state.unstartedThreadId = null;
      await this.save();
    } catch (error) {
      Object.assign(this.state, previous);
      await this.send(`Could not switch branches: ${error.message}`);
      return;
    }
    await this.newSession();
    await this.send(`Branch selected: \`${branch}\`. A new conversation will use this branch.`);
  }

  async sessions() {
    if (!this.state.projectPath) { await this.send('Choose a project first with /workspace.'); return; }
    let sessions;
    try { sessions = await this.listSessions(this.state.projectPath); }
    catch { await this.send('Could not list saved Copilot sessions for this project.'); return; }
    const rows = sessions.slice(0, maxButtons).map(session => [this.button(
      `${session.id === this.state.threadId ? '✓ ' : ''}${(session.name || 'Untitled conversation').replace(/\s+/g, ' ').slice(0, 48)}`,
      { session: session.id },
    )]);
    rows.push([{ text: 'New conversation', callback_data: 'workspace:new' }]);
    await this.send(`**Chat sessions** · ${projectName(this.state.projectPath)}\n${sessions.length ? 'Select a saved session to continue it.' : 'No saved sessions yet.'}`, {
      reply_markup: { inline_keyboard: rows },
    });
  }

  async chooseSession(sessionId) {
    if (this.isBusy()) { await this.send('Wait for the current task to finish or stop it before changing sessions.'); return; }
    try {
      if (sessionId) await this.selectSession(sessionId);
      else await this.newSession();
      await this.send(sessionId ? 'Session selected. Send your next message.' : 'Started a new conversation. Send your next message.');
    } catch {
      await this.send('Could not open that session. It may have been removed or belong to another project.');
    }
  }
  async link() {
    if (!this.state.projectPath) { await this.send('Choose a project first with /workspace.'); return; }
    const repo = this.state.repository || this.config.repository;
    if (!repo) { await this.send('This project has no GitHub repository configured. Set `repository` in config.json or use /workspace after adding one.'); return; }
    try {
      const url = copilotLaunchUrl(undefined, { repo, ...(this.state.branch && { branch: this.state.branch }) });
      await this.send('Open this project in the GitHub Copilot app.', {
        reply_markup: { inline_keyboard: [[{ text: 'Open GitHub Copilot', url }]] },
      });
    } catch (error) {
      await this.send(`Could not create the GitHub link: ${error.message}`);
    }
  }

  async callback(data) {
    if (!data?.startsWith('workspace:')) return false;
    if (data === 'workspace:show') { await this.show(); return true; }
    if (data === 'workspace:repos') { await this.repositories(); return true; }
    if (data === 'workspace:sessions') { await this.sessions(); return true; }
    if (data === 'workspace:branches') { await this.branches(); return true; }
    if (data === 'workspace:new') { await this.chooseSession(null); return true; }
    if (data === 'workspace:newbranch') { await this.newBranchPrompt(); return true; }
    if (data === 'workspace:link') { await this.link(); return true; }
    const key = data.slice('workspace:'.length);
    const action = this.actions.get(key);
    this.actions.delete(key);
    if (!action || action.expires <= Date.now()) {
      await this.send('This workspace menu expired. Open /workspace again.');
      return true;
    }
    if (action.project) await this.chooseProject(action.project);
    else if (action.repo) await this.clone(action.repo);
    else if (action.branch) await this.chooseBranch(action.branch);
    else if (action.session) await this.chooseSession(action.session);
    return true;
  }
}
