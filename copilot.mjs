import { randomUUID } from 'node:crypto';
import { EventEmitter } from 'node:events';
import { createRequire } from 'node:module';

const require = createRequire(new URL('./runtime/package.json', import.meta.url));
const { CopilotClient, RuntimeConnection } = require('@microsoft/copilot-sdk');

const PERMISSION_MODES = { auto: 'assisted', ask: 'manual', full: 'allow-all' };
const SDK_PERMISSION_MODES = new Set(['assisted', 'manual', 'allow-all']);

function permissionMode(value) {
  if (SDK_PERMISSION_MODES.has(value)) return value;
  return PERMISSION_MODES[value] || 'assisted';
}

function providersFor(config, env) {
  const providers = Array.isArray(config.providers) ? [...config.providers] : [];
  if (env.NTNU_API_KEY && !providers.some(provider => provider?.name === 'ntnu')) {
    providers.push({
      name: 'ntnu',
      type: 'openai',
      baseUrl: 'https://llm.hpc.ntnu.no/v1',
      apiKeyEnv: 'NTNU_API_KEY',
      models: [
        { id: 'mistralai/Mistral-Medium-3.5-128B', name: 'NTNU · Mistral Medium 3.5 128B', toolCalls: true },
        { id: 'moonshotai/Kimi-K2.6', name: 'NTNU · Kimi K2.6', toolCalls: true },
        { id: 'Inferact/GLM-5.3-NVFP4', name: 'NTNU · GLM 5.3 NVFP4', toolCalls: true },
      ],
    });
  }
  return providers;
}

export function configuredModels(config, env = process.env) {
  return providersFor(config, env).flatMap(provider => {
    if (!/^[\w.-]+$/.test(provider?.name || '') || typeof provider.baseUrl !== 'string' || !Array.isArray(provider.models)) return [];
    if (provider.apiKeyEnv && !env[provider.apiKeyEnv]) return [];
    if (provider.bearerTokenEnv && !env[provider.bearerTokenEnv]) return [];
    return provider.models.filter(model => typeof model?.id === 'string' && model.id && model.toolCalls === true)
      .map(model => ({
        id: `${provider.name}/${model.id}`,
        name: model.name || `${provider.name}/${model.id}`,
        provider: provider.name,
        wireModel: model.wireModel || model.id,
        ...(model.modelId && { modelId: model.modelId }),
        ...(model.maxPromptTokens && { maxPromptTokens: model.maxPromptTokens }),
        ...(model.maxContextWindowTokens && { maxContextWindowTokens: model.maxContextWindowTokens }),
        ...(model.maxOutputTokens && { maxOutputTokens: model.maxOutputTokens }),
        capabilities: {
          supports: {
            toolCalls: true,
            ...(model.vision === true && { vision: true }),
            ...(model.reasoning === true && { reasoning: true }),
          },
        },
      }));
  });
}

function providerOptions(config, models, env) {
  const names = new Set(models.map(model => model.provider));
  const providers = providersFor(config, env).filter(provider => names.has(provider.name));
  return {
    providers: providers.map(provider => ({
      name: provider.name,
      type: provider.type || 'openai',
      baseUrl: provider.baseUrl,
      ...(provider.apiKeyEnv && env[provider.apiKeyEnv] && { apiKey: env[provider.apiKeyEnv] }),
      ...(provider.bearerTokenEnv && env[provider.bearerTokenEnv] && { bearerToken: env[provider.bearerTokenEnv] }),
      ...(provider.wireApi && { wireApi: provider.wireApi }),
      ...(provider.azure && { azure: provider.azure }),
      ...(provider.headers && { headers: provider.headers }),
    })),
    models: models.map(({ id, name, provider, wireModel, modelId, maxPromptTokens, maxContextWindowTokens, maxOutputTokens, capabilities }) => ({
      id: id.slice(provider.length + 1),
      name,
      provider,
      wireModel,
      ...(modelId && { modelId }),
      ...(maxPromptTokens && { maxPromptTokens }),
      ...(maxContextWindowTokens && { maxContextWindowTokens }),
      ...(maxOutputTokens && { maxOutputTokens }),
      capabilities,
    })),
  };
}

export function createSessionOptions(params, cwd, handlers, env = process.env) {  const tier = params.fusionTier || 'standard';
  const models = params.configuredModels || [];
  const defaultProvider = models.find(model => model.id === params.model)?.provider;
  return {
    model: params.model || 'fusion',
    github: { capi: { enabled: Boolean(params.copilotAuthenticated), fusionTier: tier } },
    inference: {
      ...(defaultProvider && { defaultProvider }),
      ...providerOptions(params.config || {}, models, env),
    },
    workingDirectory: params.cwd || cwd,
    ...(params.name && { name: params.name }),
    permissions: {
      mode: permissionMode(params.permissions?.mode),
      onRequest: handlers.onPermissionRequest,
    },
    interaction: {
      askUserVariant: 'legacy',
      onUserInputRequest: handlers.onUserInputRequest,
    },
    state: { infiniteSessions: { enabled: true } },
    ...(params.developerInstructions && {
      systemMessage: { mode: 'append', content: params.developerInstructions },
    }),
  };
}

/** GitHub Copilot SDK transport for the Telegram bridge. */
export class Copilot extends EventEmitter {
  constructor(cwd, baseDirectory, handlers) {
    super();
    this.cwd = cwd;
    this.handlers = handlers;
    this.client = new CopilotClient({
      mode: 'coding-agent',
      runtime: RuntimeConnection.forSpawnedStdio({ workingDirectory: cwd, baseDirectory }),
    });
    this.session = undefined;
    this.activeTurnId = undefined;
    this.turnError = false;
    this.finalReply = '';
  }

  async initialize(model = 'fusion') {
    await this.client.start();
    const auth = await this.client.getAuthStatus();
    this.authenticated = auth.isAuthenticated;
    if (!this.authenticated && model === 'fusion') {
      throw new Error('Sign in to GitHub Copilot for this account, then restart the bridge.');
    }
  }

  attachSession(session) {
    this.session = session;
    session.on(event => {
      if (session !== this.session) return;
      this.emit('notification', {
        method: 'copilot/event',
        params: { threadId: session.sessionId, event },
      });
    });
  }

  async call(method, params = {}) {
    if (method === 'thread/start' || method === 'thread/resume') {
      const options = createSessionOptions({
        ...params,
        copilotAuthenticated: this.authenticated,
      }, this.cwd, this.handlers);
      const session = method === 'thread/resume'
        ? await this.client.resumeSession(params.threadId, options)
        : await this.client.createSession(options);
      this.attachSession(session);
      return {
        thread: { id: session.sessionId },
        model: params.model || 'fusion',
        fusionTier: params.fusionTier || 'standard',
        permissionModeResult: session.permissionModeResult,
      };
    }
    if (method === 'thread/list') {
      const cwd = params.cwd || this.cwd;
      const sessions = await this.client.listSessions();
      return {
        data: sessions
          .filter(session => !session.context?.workingDirectory || session.context.workingDirectory === cwd)
          .sort((a, b) => b.modifiedTime - a.modifiedTime)
          .map(session => ({
            id: session.sessionId,
            name: session.summary || 'Copilot conversation',
            preview: session.summary || '',
            modifiedTime: session.modifiedTime,
            branch: session.context?.branch,
            repository: session.context?.repository,
          })),
      };
    }
    if (method === 'turn/start') {
      if (!this.session) throw new Error('No Copilot session is active.');
      if (params.model === 'fusion' && !this.authenticated) {
        throw new Error('Sign in to GitHub Copilot for this account, then restart the bridge.');
      }
      await this.session.setModel(params.model || 'fusion', {
        ...(params.model === 'fusion' && { fusionTier: params.fusionTier || 'standard' }),
      });
      this.activeTurnId = randomUUID();
      this.turnError = false;
      this.finalReply = '';
      await this.session.send({
        prompt: params.input?.map(item => item.text || '').join('\n') || '',
        clientTurnId: this.activeTurnId,
      });
      return { turn: { id: this.activeTurnId } };
    }
    if (method === 'turn/interrupt') {
      await this.session?.abort();
      return {};
    }
    if (method === 'turn/steer') {
      if (!this.session || params.expectedTurnId !== this.activeTurnId) {
        throw new Error('The active Copilot task has changed.');
      }
      const text = params.input?.map(item => item.text || '').join('\n') || '';
      await this.session.send({
        prompt: text,
        mode: 'immediate',
        clientTurnId: params.clientUserMessageId || randomUUID(),
      });
      return { turnId: this.activeTurnId };
    }
    if (method === 'account.getQuota') return this.client.rpc.account.getQuota({});
    if (method === 'session.usage.getMetrics') {
      if (!this.session) throw new Error('No Copilot session is active.');
      return this.session.rpc.usage.getMetrics();
    }
    throw new Error(`Unsupported Copilot bridge operation: ${method}`);
  }

  async close() {
    const session = this.session;
    this.session = undefined;
    try {
      if (session) await session.disconnect();
    } finally {
      const errors = await this.client.stop();
      for (const error of errors) console.error('Copilot runtime cleanup failed:', error.message);
    }
  }
}
