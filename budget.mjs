// Standard API rates per million text tokens, checked 2026-11-20.
// https://developers.openai.com/api/docs/pricing
const RATES = {
  'gpt-6-luna': { input: 0.10, cachedInput: 0.01, output: 0.50 },
  'gpt-6.1-terra': { input: 1, cachedInput: 0.05, output: 5 },
  'gpt-6.2-sol': { input: 2, cachedInput: 0.10, output: 10 },
  'gpt-6.2-astra': { input: 8, cachedInput: 0.40, output: 40 },
};

const PROFILES = {
  simple: [['gpt-6-luna', 'low'], ['gpt-6.1-terra', 'low'], ['gpt-6.2-sol', 'low']],
  visual: [['gpt-6.1-terra', 'medium'], ['gpt-6.2-sol', 'medium']],
  standard: [['gpt-6.2-sol', 'medium'], ['gpt-6.1-terra', 'medium']],
  complex: [['gpt-6.2-astra', 'medium'], ['gpt-6.2-sol', 'high'], ['gpt-6.1-terra', 'high']],
};

export const TASK_BUDGET_USD = 1;
export const TASK_INTERRUPT_USD = 0.80;

export function chooseModelSettings(catalog, tier) {
  for (const [model, effort] of PROFILES[tier] ?? PROFILES.standard) {
    const available = catalog.find(item => !item.hidden && (item.model ?? item.id) === model);
    if (available?.supportedReasoningEfforts?.some(option => option.reasoningEffort === effort)) {
      return { model, effort, serviceTierForTurn: 'default' };
    }
  }
  return null;
}

/** Estimate API-equivalent text cost. Aggregated usage cannot distinguish context lengths. */
export function estimateModelCost(model, tokens, { longContext = true } = {}) {
  const rates = RATES[model];
  if (!rates || !tokens || !Number.isFinite(tokens.inputTokens) || !Number.isFinite(tokens.outputTokens)) {
    return null;
  }
  const input = Math.max(0, tokens.inputTokens);
  const cached = Math.min(input, Math.max(0, tokens.cachedInputTokens || 0));
  const inputCost = (input - cached) * rates.input + cached * rates.cachedInput;
  // The protocol includes reasoning tokens in outputTokens already.
  const outputCost = Math.max(0, tokens.outputTokens) * rates.output;
  return (inputCost * (longContext ? 2 : 1) + outputCost * (longContext ? 1.5 : 1)) / 1_000_000;
}
