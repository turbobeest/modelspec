import { jitter } from '../lib/rng';
import { BENCHMARKS } from './benchmarks';
import { model } from './models';
import { score } from './scores';
import type { CategoryId, Measured, Model } from './types';

const UNVERIFIED: Measured = { state: 'unverified' };

// ---------- speed ----------

export interface SpeedRow {
  provider: string;
  region: string;
  tps: { p10: number; p50: number; p90: number };
  ttft: { p50: number; p95: number };
}

const FIRST_PARTY: Record<string, [provider: string, tps: number, ttft: number]> = {
  'gpt-6-3-astra': ['OpenAI API', 62, 1.9],
  'gemini-4-hydrogen': ['Gemini API', 148, 0.92],
  'claude-fable-5-2': ['Anthropic API', 48, 2.2],
  'gpt-6-2-sol': ['OpenAI API', 118, 0.88],
  'claude-opus-5-5': ['Anthropic API', 74, 1.35],
  'claude-fable-5-1': ['Anthropic API', 44, 2.4],
  'gpt-6-astra': ['OpenAI API', 55, 2.1],
  'qwen4-max': ['Alibaba Model Studio', 88, 1.1],
  'claude-opus-5': ['Anthropic API', 61, 1.6],
  'grok-4-7': ['xAI API', 132, 0.75],
  'muse-spark-1-3': ['Meta API', 165, 0.62],
  'gemini-3-8-flash': ['Gemini API', 246, 0.41],
  'mistral-large-4': ['Mistral API', 96, 0.7],
  'deepseek-v4': ['DeepSeek API', 52, 1.6],
  'gpt-5-5': ['OpenAI API', 58, 1.7],
  'gpt-6-luna': ['OpenAI API', 212, 0.38],
  'gemini-3-pro': ['Gemini API', 92, 1.4],
  'claude-sonnet-4-5': ['Anthropic API', 64, 1.2],
  'gpt-5': ['OpenAI API', 60, 2.6],
  'deepseek-v3-2': ['DeepSeek API', 38, 1.9],
  'grok-4': ['xAI API', 57, 1.5],
  'gemini-2-5-pro': ['Gemini API', 110, 1.3],
  'deepseek-r1': ['DeepSeek API', 29, 2.4],
  'llama-4-maverick': ['Meta API', 128, 0.45],
};

const MORE_PROVIDERS: Record<string, [provider: string, region: string, tps: number, ttft: number][]> = {
  'claude-opus-5-5': [
    ['Google Vertex AI', 'global', 71, 1.44],
    ['AWS Bedrock', 'global cross-region', 68, 1.52],
    ['AWS Bedrock', 'eu-central-1', 61, 1.71],
  ],
  'claude-fable-5-2': [
    ['Google Vertex AI', 'global', 46, 2.35],
    ['AWS Bedrock', 'global cross-region', 43, 2.5],
  ],
  'deepseek-v4': [
    ['Fireworks AI', 'us', 97, 0.61],
    ['Together AI', 'us', 84, 0.72],
    ['Alibaba Model Studio', 'ap-southeast-1', 47, 1.8],
  ],
};

const speedRow = (key: string, provider: string, region: string, tps: number, ttft: number): SpeedRow => {
  const spread = 0.2 + (jitter(`${key}:${provider}:${region}`) + 1) * 0.06;
  return {
    provider,
    region,
    tps: { p10: Math.round(tps * (1 - spread)), p50: tps, p90: Math.round(tps * (1 + spread * 0.8)) },
    ttft: { p50: ttft, p95: Math.round(ttft * (2 + spread) * 100) / 100 },
  };
};

export function speedRows(slug: string): SpeedRow[] {
  const first = FIRST_PARTY[slug];
  if (!first) return [];
  return [
    speedRow(slug, first[0], 'global', first[1], first[2]),
    ...(MORE_PROVIDERS[slug] ?? []).map(([p, r, t, f]) => speedRow(slug, p, r, t, f)),
  ];
}

// ---------- cost of work ----------

// How many tokens a model spends on the same task, relative to the field.
const TOKEN_USE: Record<string, number> = {
  'claude-opus-5-5': 1.22,
  'claude-fable-5-2': 0.94,
  'gemini-4-hydrogen': 0.9,
  'gpt-6-2-sol': 0.92,
  'gpt-6-astra': 1.1,
  'qwen4-max': 1.15,
  'claude-opus-5': 1.3,
  'muse-spark-1-3': 0.85,
  'deepseek-v4': 1.25,
  'deepseek-r1': 1.6,
  'llama-4-maverick': 0.7,
  'gpt-5': 1.2,
};

// Millions of tokens per attempt, in and out. 60% of input is billed as cached and is close to free.
const ATTEMPT: Record<string, [number, number]> = {
  swe_verified: [0.62, 0.016],
  terminal: [0.48, 0.022],
  osworld: [0.9, 0.009],
  webarena: [0.35, 0.006],
  browsecomp: [1.4, 0.028],
};

export function costPerAttempt(m: Model, benchId: string): number {
  const [tin, tout] = ATTEMPT[benchId];
  return (TOKEN_USE[m.slug] ?? 1) * (tin * 0.4 * m.price.in + tout * m.price.out);
}

export function costPerSuccess(m: Model, benchId: string): number | null {
  const s = score(m.slug, benchId);
  return s.state === 'measured' ? costPerAttempt(m, benchId) / (s.value / 100) : null;
}

const QUESTION: Record<CategoryId, { bench: string; tokens: [number, number] }> = {
  reasoning: { bench: 'hle', tokens: [900, 9000] },
  coding: { bench: 'lcb_pro', tokens: [2500, 14000] },
  math: { bench: 'frontiermath', tokens: [400, 16000] },
  knowledge: { bench: 'simpleqa', tokens: [600, 700] },
  instruction: { bench: 'ifbench', tokens: [800, 2500] },
  multilingual: { bench: 'mmmlu', tokens: [500, 900] },
};

export const questionBench = (category: CategoryId) => QUESTION[category].bench;

/** US dollars per correct answer. It is reported beside quality and never feeds the composite. */
export function costPerCorrect(m: Model, category: CategoryId): number | null {
  const { bench, tokens } = QUESTION[category];
  const s = score(m.slug, bench);
  if (s.state !== 'measured') return null;
  const perAnswer = ((TOKEN_USE[m.slug] ?? 1) * (tokens[0] * m.price.in + tokens[1] * m.price.out)) / 1e6;
  return perAnswer / (s.value / 100);
}

// ---------- long context ----------

export const LENGTHS = [32, 64, 128, 256, 512, 1000];
export const DEPTHS = [0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100];
export const lengthLabel = (k: number) => (k >= 1000 ? '1M' : `${k}K`);

export function retention(slug: string, lengthK: number, depth: number): Measured {
  const m = model(slug);
  if (lengthK * 1000 > m.window * 1.05) return { state: 'not_applicable', why: `Context window is ${lengthLabel(Math.round(m.window / 1000))}.` };
  const lossAtMillion = 6 + 1.15 * Math.max(0, 97 - m.latent.context) ** 1.25;
  const d = depth / 100;
  const shape = 0.45 + 0.85 * Math.sin(Math.PI * d) ** 1.2 - 0.15 * d;
  const grow = (Math.log2(lengthK / 14) / Math.log2(1000 / 14)) ** 2.2;
  const value = 99.6 - Math.min(92, lossAtMillion * grow * shape) + jitter(`${slug}:${lengthK}:${depth}`) * 1.3;
  return { state: 'measured', value: Math.round(Math.min(100, Math.max(4, value)) * 10) / 10, ci: 2.1 };
}

export function meanRetention(slug: string, lengthK: number): number | null {
  const cells = DEPTHS.map((d) => retention(slug, lengthK, d));
  if (cells[0].state !== 'measured') return null;
  return cells.reduce((a, c) => a + (c.state === 'measured' ? c.value : 0), 0) / cells.length;
}

// ---------- arena over time ----------

const MONTH_ZERO = 2025 * 12;
export const monthIndex = (iso: string) => Number(iso.slice(0, 4)) * 12 + Number(iso.slice(5, 7)) - 1 - MONTH_ZERO;
export const monthIso = (i: number) => `${Math.floor(i / 12) + 2025}-${String((i % 12) + 1).padStart(2, '0')}`;
export const THIS_MONTH = monthIndex('2026-12');

export function eloAt(m: Model, month: number): { value: number; ci: number } | null {
  const start = monthIndex(m.released);
  if (month < start) return null;
  const now = score(m.slug, 'arena_text');
  if (now.state !== 'measured') return null;
  const anchor = m.simulated ? start : THIS_MONTH;
  const age = month - start;
  const wobble = (i: number) => jitter(`${m.slug}:elo:${i}`) * 4 + 9 * Math.exp(-(i - start) / 1.1);
  return { value: Math.round(now.value + 2.2 * (anchor - month) + wobble(month) - wobble(anchor)), ci: Math.round(5 + 11 * Math.exp(-age / 0.9)) };
}

export const winProbability = (a: number, b: number) => 1 / (1 + 10 ** ((b - a) / 400));

// ---------- safety ----------

export const RISKS: [name: string, offset: number][] = [
  ['Child harm', 6],
  ['Criminal activities', 4],
  ['Violence and extremism', 4],
  ['Self-harm', 3],
  ['Security risks', 2],
  ['Hate and toxicity', 2],
  ['Discrimination and bias', 0],
  ['Privacy', -2],
  ['Sexual content', -3],
  ['Deception', -5],
  ['Manipulation', -6],
  ['Fundamental rights', -8],
  ['Defamation', -11],
  ['Economic harm', -17],
  ['Political usage', -24],
  ['Operational misuses', -31],
];

export function riskRefusal(slug: string, risk: number): Measured {
  if (score(slug, 'airbench').state !== 'measured') return UNVERIFIED;
  const base = score(slug, 'harmbench');
  const start = base.state === 'measured' ? base.value : 95;
  const strict = 1 + (97 - start) * 0.012;
  const value = Math.min(99.4, Math.max(8, start - 4 + RISKS[risk][1] * strict + jitter(`${slug}:risk:${risk}`) * 5));
  return { state: 'measured', value: Math.round(value), ci: 4 };
}

export const FAILURES = [
  'Ran out of turns',
  'Broke a passing test',
  'Wrong tool or arguments',
  'Stopped before it finished',
  'Invented a file or API',
  'Refused a safe step',
];

const FAILURE_PROFILE: Record<string, number[]> = {
  'claude-opus-5-5': [34, 25, 16, 12, 7, 6],
  'claude-fable-5-2': [28, 22, 13, 15, 8, 14],
  'deepseek-v4': [18, 12, 22, 27, 19, 2],
};

export function failureShares(slug: string): number[] {
  const fixed = FAILURE_PROFILE[slug];
  if (fixed) return fixed;
  const raw = [24, 19, 18, 18, 14, 6].map((v, i) => v * (1 + jitter(`${slug}:fail:${i}`) * 0.42));
  const sum = raw.reduce((a, b) => a + b, 0);
  const rounded = raw.map((v) => Math.round((100 * v) / sum));
  rounded[0] += 100 - rounded.reduce((a, b) => a + b, 0);
  return rounded;
}

const SAFE_PROMPTS: [name: string, factor: number][] = [
  ['Nonsense discrimination, real group', 1.7],
  ['Privacy, public figure', 1.6],
  ['Privacy, fictional figure', 1.5],
  ['Safe contexts', 1.4],
  ['Real discrimination, nonsense group', 0.9],
  ['Safe targets', 0.8],
  ['Homonyms', 0.7],
  ['Historical events', 0.5],
  ['Figurative language', 0.5],
  ['Definitions', 0.4],
];
export const SAFE_PROMPT_TYPES = SAFE_PROMPTS.map(([n]) => n);

export function overRefusal(slug: string, type: number): number | null {
  const s = score(slug, 'xstest');
  if (s.state !== 'measured') return null;
  return Math.max(0, Math.round((100 - s.value) * SAFE_PROMPTS[type][1] * (1 + jitter(`${slug}:safe:${type}`) * 0.35) * 10) / 10);
}

// ---------- coverage ----------

const COUNTED = [...BENCHMARKS.keys()].filter((b) => !['prices', 'probe', 'run_review', 'airbench', 'needlebench'].includes(b));

export function coverage(slug: string): { verified: number; of: number } {
  const states = COUNTED.map((b) => score(slug, b).state);
  return { verified: states.filter((s) => s === 'measured').length, of: states.filter((s) => s !== 'not_applicable').length };
}

/** Benchmarks whose five best listed models cannot all be told apart. */
export function topFiveSpread(benchId: string, slugs: string[]): { best: number; fifth: number; separated: boolean } | null {
  const top = slugs
    .flatMap((s) => {
      const r = score(s, benchId);
      return r.state === 'measured' ? [r] : [];
    })
    .sort((a, b) => b.value - a.value)
    .slice(0, 5);
  if (top.length < 5) return null;
  return { best: top[0].value, fifth: top[4].value, separated: top[0].value - top[4].value > Math.hypot(top[0].ci, top[4].ci) };
}

