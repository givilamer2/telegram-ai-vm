import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { McpClient, getSnapshot, getThreadDetail } from '../lib/t3.mjs';

function fakeClient({ threads = [], projects = [], pending = {}, queues = {}, detail = null } = {}) {
  return {
    async callTool(name, args = {}) {
      if (name === 't3_environment_read') {
        return {
          environmentId: 'env-1',
          label: args.environmentId ? 'remote' : 't3code',
          serverVersion: '0.1.13',
          platform: { os: 'linux', arch: 'arm64' }
        };
      }
      if (name === 't3_project_list') {
        return { projects, nextCursor: null };
      }
      if (name === 't3_thread_list') {
        return { threads, nextCursor: null, total: threads.length };
      }
      if (name === 't3_pending_request') {
        return { requestIds: pending[args.threadId] || [] };
      }
      if (name === 't3_queue') {
        return { items: queues[args.threadId] || [] };
      }
      if (name === 't3_thread_read') {
        return detail;
      }
      throw new Error(`unexpected tool ${name}`);
    }
  };
}

test('getSnapshot maps projects, threads, pending requests, and PRs', async () => {
  const threads = [
    {
      threadId: 't-run', projectId: 'p-1', title: 'Running thread', status: 'running',
      itemCount: 1200, runCount: 3, branch: 'main', model: 'provider/model-a',
      openPullRequestCount: 1, pullRequestCount: 2, blockedOnThreadWait: false,
      updatedAt: '2026-01-02T03:04:05.000Z'
    },
    {
      threadId: 't-wait', projectId: 'p-1', title: 'Waiting thread', status: 'waiting',
      itemCount: 30, openPullRequestCount: 0, blockedOnThreadWait: true,
      updatedAt: '2026-01-02T03:05:05.000Z'
    },
    {
      threadId: 't-done', projectId: 'p-2', title: 'Done thread', status: 'completed',
      itemCount: 5, openPullRequestCount: 0, blockedOnThreadWait: false,
      updatedAt: '2026-01-02T02:00:00.000Z'
    }
  ];
  const projects = [
    { id: 'p-1', title: 'Project One', workspaceRoot: '/work/one', repositoryIdentity: { displayName: 'owner/one' }, updatedAt: '2026-01-01T00:00:00.000Z' },
    { id: 'p-2', title: 'Project Two', workspaceRoot: '/work/two', repositoryIdentity: null, updatedAt: '2026-01-01T00:00:00.000Z' }
  ];
  const client = fakeClient({
    threads,
    projects,
    pending: { 't-run': ['req-1', 'req-2'] },
    queues: { 't-run': [{ text: 'queued' }] }
  });

  const snapshot = await getSnapshot({ client, includeLinked: false });
  assert.equal(snapshot.totals.environments, 1);
  assert.equal(snapshot.totals.projects, 2);
  assert.equal(snapshot.totals.threads, 3);
  assert.equal(snapshot.totals.running, 1);
  assert.equal(snapshot.totals.waiting, 1);
  assert.equal(snapshot.totals.needsInput, 2);
  assert.equal(snapshot.totals.openPRs, 1);

  const running = snapshot.threads.find(thread => thread.threadId === 't-run');
  assert.equal(running.environmentLabel, 't3code');
  assert.equal(running.projectTitle, 'Project One');
  assert.equal(running.pendingRequestCount, 2);
  assert.equal(running.queuedMessages, 1);

  const one = snapshot.projects.find(project => project.id === 'p-1');
  assert.equal(one.threadCount, 2);
  assert.equal(one.activeCount, 2);
  assert.equal(one.statusCounts.running, 1);
  assert.equal(one.statusCounts.waiting, 1);
  assert.equal(one.repository, 'owner/one');
});

test('getSnapshot includes linked environments and marks unreachable ones', async () => {
  const client = {
    async callTool(name, args = {}) {
      if (name === 't3_environment_read') {
        if (args.environmentId === 'env-down') throw new Error('unreachable');
        return {
          environmentId: args.environmentId || 'env-local',
          label: args.environmentId ? 'remote' : 'local',
          serverVersion: '0.1.13',
          platform: { os: 'linux', arch: 'arm64' }
        };
      }
      const scope = args.environmentId ? 'remote' : 'local';
      if (name === 't3_project_list') {
        return {
          projects: [{
            id: `${scope}-p`,
            title: `${scope} project`,
            workspaceRoot: `/work/${scope}`,
            repositoryIdentity: null,
            updatedAt: '2026-01-01T00:00:00.000Z'
          }],
          nextCursor: null
        };
      }
      if (name === 't3_thread_list') {
        return {
          threads: [{
            threadId: `${scope}-t`,
            projectId: `${scope}-p`,
            title: `${scope} thread`,
            status: 'running',
            itemCount: 10,
            openPullRequestCount: 0,
            blockedOnThreadWait: false,
            updatedAt: '2026-01-02T00:00:00.000Z'
          }],
          nextCursor: null,
          total: 1
        };
      }
      if (name === 't3_pending_request') return { requestIds: [] };
      if (name === 't3_queue') return { items: [] };
      throw new Error(`unexpected ${name}`);
    }
  };

  const snapshot = await getSnapshot({
    client,
    linkedEnvironments: {
      environments: [
        { id: 'env-2', label: 'remote' },
        { id: 'env-down', label: 'down' }
      ],
      error: null
    }
  });

  assert.equal(snapshot.totals.environments, 3);
  assert.equal(snapshot.totals.projects, 2);
  assert.equal(snapshot.totals.threads, 2);
  assert.equal(snapshot.environments.find(env => env.id === 'env-2').reachable, true);
  assert.equal(snapshot.environments.find(env => env.id === 'env-2').local, false);
  assert.equal(snapshot.environments.find(env => env.id === 'env-down').reachable, false);
  assert.equal(snapshot.environments.find(env => env.id === 'env-down').error, 'unreachable');
  assert.equal(snapshot.threads.find(thread => thread.threadId === 'remote-t').environmentLabel, 'remote');
  assert.equal(snapshot.threads.find(thread => thread.threadId === 'remote-t').projectTitle, 'remote project');
});

test('getThreadDetail keeps text items and queue metadata', async () => {
  const client = {
    async callTool(name) {
      if (name === 't3_thread_read') {
        return {
          thread: { threadId: 't-1', projectId: 'p-1', title: 'Detail', status: 'running', model: 'm' },
          recentRuns: [{ runId: 'r1' }],
          items: [
            { position: 2, createdBy: 'agent', type: 'assistant_message', text: 'answer', updatedAt: '2026-01-02T03:05:00.000Z' },
            { position: 1, createdBy: 'user', type: 'user_message', text: 'question', updatedAt: '2026-01-02T03:04:00.000Z' },
            { position: 3, createdBy: 'agent', type: 'tool_call', text: '', updatedAt: '2026-01-02T03:06:00.000Z' }
          ]
        };
      }
      if (name === 't3_pending_request') return { requestIds: ['req'] };
      if (name === 't3_queue') return { items: [{ queuedRunId: 'q1', text: 'later' }] };
      if (name === 't3_environment_read') return { label: 't3code' };
      throw new Error(`unexpected ${name}`);
    }
  };

  const detail = await getThreadDetail({ client, environmentId: null, threadId: 't-1' });
  assert.equal(detail.thread.environmentLabel, 't3code');
  assert.equal(detail.items.length, 2);
  assert.equal(detail.items[0].text, 'answer');
  assert.deepEqual(detail.pendingRequestIds, ['req']);
  assert.deepEqual(detail.queue, [{ id: 'q1', text: 'later' }]);
});

test('McpClient initializes, keeps a session, and parses SSE results', async () => {
  let initializeCount = 0;
  const seenSessions = [];
  const server = http.createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    const message = JSON.parse(body);
    if (message.method === 'initialize') {
      initializeCount += 1;
      res.writeHead(200, { 'content-type': 'application/json', 'mcp-session-id': `session-${initializeCount}` });
      res.end(JSON.stringify({ jsonrpc: '2.0', id: message.id, result: { protocolVersion: '2025-06-18' } }));
      return;
    }
    if (message.method === 'notifications/initialized') {
      res.writeHead(202);
      res.end();
      return;
    }
    seenSessions.push(req.headers['mcp-session-id']);
    if (message.params.name === 'sse') {
      res.writeHead(200, { 'content-type': 'text/event-stream' });
      res.end(`event: message\ndata: ${JSON.stringify({ jsonrpc: '2.0', id: message.id, result: { structuredContent: { ok: true } } })}\n\n`);
      return;
    }
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ jsonrpc: '2.0', id: message.id, result: { content: [{ type: 'text', text: '{"ok":true}' }] } }));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const port = server.address().port;
  try {
    const client = new McpClient({ url: `http://127.0.0.1:${port}/mcp`, token: 'test' });
    assert.deepEqual(await client.callTool('plain'), { ok: true });
    assert.deepEqual(await client.callTool('sse'), { ok: true });
    assert.equal(initializeCount, 1);
    assert.deepEqual(seenSessions, ['session-1', 'session-1']);
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
});
