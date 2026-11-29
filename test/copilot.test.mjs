import test from 'node:test';
import assert from 'node:assert/strict';
import { configuredModels, createSessionOptions } from '../copilot.mjs';

test('NTNU model is available only when its key is provided', () => {
  const config = {};
  assert.deepEqual(configuredModels(config, {}), []);
  const models = configuredModels(config, { NTNU_API_KEY: 'test-key' });
  assert.equal(models.length, 3);
  assert.equal(models[0].id, 'ntnu/mistralai/Mistral-Medium-3.5-128B');
  assert.equal(models[0].wireModel, 'mistralai/Mistral-Medium-3.5-128B');
});

test('custom providers require credentials and explicitly supported tool calls', () => {
  const config = {
    providers: [{
      name: 'test',
      baseUrl: 'https://example.invalid/v1',
      apiKeyEnv: 'TEST_API_KEY',
      models: [
        { id: 'tool-model', toolCalls: true },
        { id: 'text-only-model', toolCalls: false },
      ],
    }],
  };
  assert.deepEqual(configuredModels(config, {}), []);
  assert.deepEqual(configuredModels(config, { TEST_API_KEY: 'test-key' }).map(model => model.id), ['test/tool-model']);
});

test('selected custom models set the SDK default provider and keep credentials in environment', () => {
  const env = { TEST_API_KEY: 'test-key' };
  const config = {
    providers: [{
      name: 'test',
      baseUrl: 'https://example.invalid/v1',
      apiKeyEnv: 'TEST_API_KEY',
      models: [{ id: 'tool-model', toolCalls: true }],
    }],
  };
  const models = configuredModels(config, env);
  const options = createSessionOptions({
    model: models[0].id,
    configuredModels: models,
    config,
    copilotAuthenticated: false,
  }, 'C:\\workspace', {}, env);
  assert.equal(options.inference.defaultProvider, 'test');
  assert.equal(options.inference.providers[0].apiKey, 'test-key');
  assert.equal(options.inference.models[0].id, 'tool-model');
  assert.equal(options.github.capi.enabled, false);

  const fusion = createSessionOptions({
    model: 'fusion',
    fusionTier: 'standard',
    configuredModels: models,
    config,
    copilotAuthenticated: true,
  }, 'C:\\workspace', {}, env);
  assert.equal(fusion.model, 'fusion');
  assert.equal(fusion.github.capi.fusionTier, 'standard');
  assert.equal(fusion.github.capi.enabled, true);
  assert.equal(fusion.inference.defaultProvider, undefined);
});
