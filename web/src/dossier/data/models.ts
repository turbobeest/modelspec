import type { LabId, Model } from './types';

export const LABS: Record<LabId, { name: string; mono: string }> = {
  anthropic: { name: 'Anthropic', mono: 'A' },
  openai: { name: 'OpenAI', mono: 'O' },
  google: { name: 'Google', mono: 'G' },
  xai: { name: 'xAI', mono: 'x' },
  deepseek: { name: 'DeepSeek', mono: 'D' },
  meta: { name: 'Meta', mono: 'M' },
  mistral: { name: 'Mistral', mono: 'Mi' },
  qwen: { name: 'Qwen', mono: 'Q' },
  simulated: { name: 'Simulated', mono: 'S' },
};

type Row = [
  lab: LabId,
  slug: string,
  name: string,
  short: string,
  released: string,
  priceIn: number,
  priceOut: number,
  weights: 'open' | 'closed',
  windowK: number,
  composite: number,
  offsets: [reasoning: number, coding: number, math: number, knowledge: number, instruction: number, multilingual: number],
  agentic: number,
  vision: number | null,
  context: number,
  prior?: string,
];

// Names and release dates are public. Scores and some prices are synthetic.
const ROWS: Row[] = [
  ['openai', 'gpt-6-3-astra', 'GPT-6.3 Astra', 'GPT-6.3 Astra', '2026-12-11', 10, 50, 'closed', 1050, 93.1, [1.5, -0.5, 2.5, 0, -1, -2.5], 93.6, 93.5, 93, 'gpt-6-astra'],
  ['google', 'gemini-4-hydrogen', 'Gemini 4 Hydrogen', 'Gemini 4 Hydrogen', '2026-11-12', 2.5, 15, 'closed', 1048, 92.4, [0.5, -2.5, 0.5, 2, -2, 1.5], 89.4, 95.4, 96, 'gemini-3-pro'],
  ['anthropic', 'claude-fable-5-2', 'Claude Fable 5.2', 'Fable 5.2', '2026-11-09', 10, 50, 'closed', 1000, 92.2, [1.5, 2, -0.5, -0.5, 1, -3.5], 95, 90.5, 94, 'claude-fable-5-1'],
  ['openai', 'gpt-6-2-sol', 'GPT-6.2 Sol', 'GPT-6.2 Sol', '2026-11-17', 2, 10, 'closed', 1050, 90.1, [0, 0.5, 1.5, -0.5, 0.5, -2], 91.8, 89, 89, 'gpt-5-5'],
  ['anthropic', 'claude-opus-5-5', 'Claude Opus 5.5', 'Opus 5.5', '2026-09-22', 4, 20, 'closed', 1000, 89.6, [0, 4, -2, -0.5, 2.5, -4], 94.4, 87.4, 91, 'claude-opus-5'],
  ['anthropic', 'claude-fable-5-1', 'Claude Fable 5.1', 'Fable 5.1', '2026-09-01', 10, 50, 'closed', 1000, 89.4, [1.5, 1.5, -1, 0, 1, -3], 91.9, 88, 92],
  ['openai', 'gpt-6-astra', 'GPT-6 Astra', 'GPT-6 Astra', '2026-09-03', 10, 50, 'closed', 1050, 88.9, [1, -1, 2.5, 0.5, -1, -2], 88.6, 89.5, 90, 'gpt-5-5'],
  ['qwen', 'qwen4-max', 'Qwen4 Max', 'Qwen4 Max', '2026-11-16', 2, 6, 'closed', 1000, 87, [-1.5, 0, 1.5, -2, -1.5, 3.5], 85, 84, 85],
  ['anthropic', 'claude-opus-5', 'Claude Opus 5', 'Opus 5', '2026-07-24', 5, 25, 'closed', 1000, 85.8, [-0.5, 4, -2.5, 0, 2.5, -3.5], 90.6, 84.5, 87],
  ['xai', 'grok-4-7', 'Grok 4.7', 'Grok 4.7', '2026-09-21', 2, 6, 'closed', 500, 85.5, [2.5, -0.5, 3, 0.5, -4, -1.5], 82, 82, 82, 'grok-4'],
  ['meta', 'muse-spark-1-3', 'Muse Spark 1.3', 'Muse Spark 1.3', '2026-09-02', 1.25, 4.25, 'closed', 1048, 84, [-1, -2, -1, 1, 1.5, 1.5], 79.5, 86, 80, 'llama-4-maverick'],
  ['google', 'gemini-3-8-flash', 'Gemini 3.8 Flash', 'Gemini 3.8 Flash', '2026-09-02', 0.75, 3.75, 'closed', 1048, 83.5, [-1, -2, 0, 1, -0.5, 2.5], 81, 87.5, 90],
  ['mistral', 'mistral-large-4', 'Mistral Large 4', 'Mistral Large 4', '2026-10-06', 1.5, 4.5, 'open', 256, 83, [-2, 0.5, -2, -1, 0.5, 4], 80.5, 78, 74],
  ['deepseek', 'deepseek-v4', 'DeepSeek V4', 'DeepSeek V4', '2026-08-12', 0.435, 0.87, 'open', 1000, 82.4, [0.5, 2.5, 3.5, -4.5, -2.5, 0.5], 83.4, null, 81, 'deepseek-v3-2'],
  ['openai', 'gpt-5-5', 'GPT-5.5', 'GPT-5.5', '2026-04-23', 5, 30, 'closed', 1050, 81, [0.5, 0.5, 1.5, 0, -0.5, -2], 82, 82, 80, 'gpt-5'],
  ['openai', 'gpt-6-luna', 'GPT-6 Luna', 'GPT-6 Luna', '2026-09-22', 0.1, 0.5, 'closed', 1050, 77, [-1.5, 0.5, 1, -4, 2.5, 1.5], 76, 75, 72],
  ['google', 'gemini-3-pro', 'Gemini 3 Pro', 'Gemini 3 Pro', '2025-11-18', 2, 12, 'closed', 1048, 74, [1, -3, 0, 3, -2, 1], 71, 84, 82, 'gemini-2-5-pro'],
  ['anthropic', 'claude-sonnet-4-5', 'Claude Sonnet 4.5', 'Sonnet 4.5', '2025-09-29', 3, 15, 'closed', 200, 69, [-1.5, 6, -4, -1, 3, -2.5], 75, 70, 68],
  ['openai', 'gpt-5', 'GPT-5', 'GPT-5', '2025-08-07', 1.25, 10, 'closed', 400, 68, [1, 1, 2, 0, -1, -3], 68.5, 74, 67],
  ['deepseek', 'deepseek-v3-2', 'DeepSeek V3.2', 'DeepSeek V3.2', '2025-12-01', 0.14, 0.28, 'open', 131, 67, [0, 2, 4, -4, -2, 0], 67, null, 60, 'deepseek-r1'],
  ['xai', 'grok-4', 'Grok 4', 'Grok 4', '2025-07-09', 3, 15, 'closed', 256, 66, [4, -3, 3, 1, -4, -1], 61, 66, 62],
  ['google', 'gemini-2-5-pro', 'Gemini 2.5 Pro', 'Gemini 2.5 Pro', '2025-03-20', 1.25, 10, 'closed', 1048, 63, [1, -3, 0, 3, -2, 1], 57, 72, 70],
  ['deepseek', 'deepseek-r1', 'DeepSeek R1', 'DeepSeek R1', '2025-01-20', 0.55, 2.19, 'open', 131, 58, [2, 0, 6, -4, -5, 1], 47, null, 50],
  ['meta', 'llama-4-maverick', 'Llama 4 Maverick', 'Llama 4 Maverick', '2025-04-05', 0.5, 0.5, 'open', 1048, 51, [-4, -5, -7, 4, 5, 7], 44, 60, 48],
];

// Placeholders for models that do not exist. They carry no lab and are not a forecast.
const SIMULATED: [released: string, priceIn: number, priceOut: number, composite: number, agentic: number, vision: number, context: number][] = [
  ['2027-01-21', 3, 15, 94, 94.5, 93, 94],
  ['2027-02-09', 0.5, 2, 86.8, 85, 86, 86],
  ['2027-02-26', 5, 25, 95.1, 96, 92, 95],
  ['2027-03-18', 1.5, 6, 91.6, 91, 91, 91],
  ['2027-04-08', 8, 40, 96, 95.5, 96, 96],
  ['2027-04-29', 0.15, 0.6, 83.5, 82, 83, 83],
  ['2027-05-20', 2.5, 12, 94.6, 95, 95, 95],
  ['2027-06-08', 10, 45, 96.8, 97, 96, 97],
];

const SIM_OFFSETS = [
  [0.5, 1, -0.5, 0, 0.5, -1.5],
  [-1, 0.5, 1, -1.5, 0, 1],
  [1, 1.5, 0.5, -0.5, -0.5, -2],
  [-0.5, 0, 1, 0, -1, 0.5],
  [1, 0, 1, 0.5, -1, -1.5],
  [-1, 0.5, 1, -2, 1, 0.5],
  [0, -1, 0.5, 1, -0.5, 0],
  [1, 0.5, 0.5, 0, -0.5, -1.5],
];

export const MODELS: Model[] = ROWS.map(
  ([lab, slug, name, short, released, pin, pout, weights, windowK, composite, offsets, agentic, vision, context, prior]) => ({
    id: `${lab}/${slug}`,
    slug,
    name,
    short,
    lab,
    released,
    price: { in: pin, out: pout },
    weights,
    window: windowK * 1000,
    prior,
    simulated: false,
    latent: { composite, offsets, agentic, vision, context },
  }),
);

export const ENTRANTS: Model[] = SIMULATED.map(([released, pin, pout, composite, agentic, vision, context], i) => ({
  id: `simulated/entrant-${i + 1}`,
  slug: `entrant-${i + 1}`,
  name: `Simulated entrant ${i + 1}`,
  short: `Sim ${i + 1}`,
  lab: 'simulated',
  released,
  price: { in: pin, out: pout },
  weights: 'closed',
  window: 1_000_000,
  simulated: true,
  latent: { composite, offsets: SIM_OFFSETS[i], agentic, vision, context },
}));

export const ALL: Model[] = [...MODELS, ...ENTRANTS];

const bySlug = new Map(ALL.map((m) => [m.slug, m]));

export function model(slug: string): Model {
  const found = bySlug.get(slug);
  if (!found) throw new Error(`Unknown model: ${slug}`);
  return found;
}

export const SAMPLES = ['claude-opus-5-5', 'claude-fable-5-2', 'deepseek-v4'] as const;
export type SampleSlug = (typeof SAMPLES)[number];
