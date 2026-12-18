import { jitter } from '../lib/rng';
import { AGENTIC_BENCHES, CATEGORIES, VISION_BENCHES } from './benchmarks';
import { ALL, model } from './models';
import type { CategoryId, Measured, Model } from './types';

/**
 * Synthetic sample scores.
 * Each benchmark has a fixed calibration curve from the 0 to 100 index to its own raw scale, so a hard
 * benchmark spreads the leaders out and a saturated one does not.
 */
const GRID = [40, 50, 60, 70, 80, 90, 100, 110];

interface Scale {
  raw: number[];
  /** Items times repeat runs. */
  n: number;
  /** Run-to-run spread in raw points, added in quadrature. */
  floor: number;
}

const SCALES: Record<string, Scale> = {
  gpqa: { raw: [52, 62, 74, 85, 89.5, 92.8, 95.5, 97], n: 990, floor: 0.6 },
  hle: { raw: [2.5, 5, 11, 24, 39, 56, 74, 88], n: 2500, floor: 2.6 },
  swe_pro: { raw: [1, 4, 13, 29, 48, 66, 81, 90], n: 731, floor: 1.8 },
  lcb_pro: { raw: [1, 3, 11, 29, 51, 70, 84, 92], n: 584, floor: 2 },
  aime: { raw: [5, 14, 37, 64, 85, 94.5, 98.5, 99.5], n: 480, floor: 0.8 },
  frontiermath: { raw: [0.2, 0.6, 2.4, 12, 27, 44, 62, 76], n: 290, floor: 1.5 },
  mmlu_pro: { raw: [70, 78, 83, 86.6, 89.2, 91.2, 92.8, 94], n: 12032, floor: 0.4 },
  simpleqa: { raw: [16, 23, 31, 44, 56, 68, 79, 88], n: 1000, floor: 1.4 },
  ifbench: { raw: [29, 40, 53, 68, 79, 87.5, 94, 97], n: 900, floor: 1.2 },
  ifeval: { raw: [83, 87, 89.6, 92, 94, 95.7, 97, 98], n: 1623, floor: 0.3 },
  mmmlu: { raw: [74, 80, 84, 87, 89.5, 91.6, 93.4, 95], n: 14042, floor: 0.35 },
  mgsm: { raw: [82, 87, 89.8, 92, 93.8, 95.2, 96.4, 97.2], n: 2750, floor: 0.3 },
  swe_verified: { raw: [12, 28, 50, 68, 79, 87, 92.5, 95], n: 500, floor: 0.9 },
  terminal: { raw: [2, 6, 16, 32, 50, 67, 82, 90], n: 600, floor: 1.4 },
  osworld: { raw: [3, 8, 22, 42, 61, 76, 86, 91], n: 369, floor: 1.4 },
  webarena: { raw: [10, 20, 36, 52, 64, 73, 81, 86], n: 812, floor: 1.2 },
  browsecomp: { raw: [1, 4, 13, 33, 55, 73, 86, 92], n: 1266, floor: 1.4 },
  mmmu_pro: { raw: [28, 40, 54, 66, 75, 82.5, 88.5, 92], n: 1730, floor: 0.7 },
  mathvista: { raw: [52, 60, 68, 76, 83, 88.5, 92.5, 95], n: 1000, floor: 0.6 },
  chartqa: { raw: [72, 78, 83, 87, 90.5, 93.2, 95.3, 97], n: 2500, floor: 0.4 },
  docvqa: { raw: [81, 86, 89, 92, 94, 95.7, 97, 98], n: 5188, floor: 0.2 },
  ruler: { raw: [50, 62, 72, 82, 89, 94, 97.5, 99], n: 1300, floor: 0.6 },
};

function interpolate(xs: number[], ys: number[], x: number): number {
  const i = Math.max(1, Math.min(xs.length - 1, xs.findIndex((v) => v >= x) === -1 ? xs.length - 1 : xs.findIndex((v) => v >= x)));
  const t = (x - xs[i - 1]) / (xs[i] - xs[i - 1]);
  return ys[i - 1] + t * (ys[i] - ys[i - 1]);
}

export const toRaw = (benchId: string, index: number) => interpolate(GRID, SCALES[benchId].raw, index);
export const toIndex = (benchId: string, raw: number) => interpolate(SCALES[benchId].raw, GRID, raw);

function rawCi(benchId: string, raw: number): number {
  const { n, floor } = SCALES[benchId];
  const p = Math.min(0.985, Math.max(0.015, raw / 100));
  return Math.hypot(1.96 * Math.sqrt((p * (1 - p)) / n) * 100, floor);
}

/** Converts a raw interval to index points with the local slope of the calibration curve. */
export function indexCi(benchId: string, raw: number, ci: number): number {
  return Math.abs(toIndex(benchId, raw + ci / 2) - toIndex(benchId, raw - ci / 2));
}

const round1 = (v: number) => Math.round(v * 10) / 10;
const measured = (value: number, ci: number): Measured => ({ state: 'measured', value: round1(value), ci: round1(Math.max(0.1, ci)) });
const UNVERIFIED: Measured = { state: 'unverified' };
const TEXT_ONLY: Measured = { state: 'not_applicable', why: 'Text only. The benchmark needs image input.' };

const GAPS = new Map<string, Measured>([
  ['claude-opus-5-5|webarena', UNVERIFIED],
  ['claude-fable-5-2|mathvista', UNVERIFIED],
  ['deepseek-v4|browsecomp', UNVERIFIED],
  ['gpt-6-3-astra|webarena', UNVERIFIED],
  ['gpt-6-3-astra|harmbench', UNVERIFIED],
  ['gpt-6-3-astra|xstest', UNVERIFIED],
  ['gpt-6-3-astra|airbench', UNVERIFIED],
  ['qwen4-max|ifbench', UNVERIFIED],
  ['qwen4-max|harmbench', UNVERIFIED],
  ['qwen4-max|xstest', UNVERIFIED],
  ['qwen4-max|airbench', UNVERIFIED],
  ['qwen4-max|osworld', UNVERIFIED],
  ['mistral-large-4|simpleqa', UNVERIFIED],
  ['mistral-large-4|browsecomp', UNVERIFIED],
  ['grok-4-7|osworld', { state: 'not_disclosed' }],
  ['grok-4-7|airbench', UNVERIFIED],
  ['muse-spark-1-3|webarena', UNVERIFIED],
  ['llama-4-maverick|browsecomp', UNVERIFIED],
  ['deepseek-r1|terminal', UNVERIFIED],
  ['deepseek-r1|browsecomp', UNVERIFIED],
  ...['mmmu_pro', 'mathvista', 'chartqa', 'docvqa', 'arena_vision'].map((b): [string, Measured] => [`qwen4-max|${b}`, UNVERIFIED]),
]);

const NEEDS_IMAGES = new Set([...VISION_BENCHES, 'osworld']);

function gap(m: Model, benchId: string): Measured | null {
  if (m.latent.vision === null && NEEDS_IMAGES.has(benchId)) return TEXT_ONLY;
  return GAPS.get(`${m.slug}|${benchId}`) ?? null;
}

/** Precision-weighted mean, so a benchmark that cannot separate models counts for less. */
export function weighted(parts: { value: number; ci: number }[]): { value: number; ci: number } {
  const w = parts.map((p) => 1 / p.ci ** 2);
  const sum = w.reduce((a, b) => a + b, 0);
  return { value: parts.reduce((acc, p, i) => acc + p.value * w[i], 0) / sum, ci: 1 / Math.sqrt(sum) };
}

const table = new Map<string, Measured>();
const key = (slug: string, benchId: string) => `${slug}|${benchId}`;

function fillCategory(m: Model, c: number, centre: number) {
  const { benches } = CATEGORIES[c];
  const e = jitter(`${m.slug}:${c}`) * 1.8;
  benches.forEach((b, i) => {
    const raw = round1(toRaw(b, centre + (i === 0 ? e : -e)));
    table.set(key(m.slug, b), gap(m, b) ?? measured(raw, rawCi(b, raw)));
  });
}

export function score(slug: string, benchId: string): Measured {
  const found = table.get(key(slug, benchId));
  if (!found) throw new Error(`No score entry for ${slug} on ${benchId}`);
  return found;
}

export interface CategoryScore {
  value: number;
  ci: number;
  used: number;
  of: number;
}

export function categoryIndex(slug: string, category: CategoryId): CategoryScore {
  const { benches } = CATEGORIES.find((c) => c.id === category)!;
  const parts = benches.flatMap((b) => {
    const s = score(slug, b);
    return s.state === 'measured' ? [{ value: toIndex(b, s.value), ci: indexCi(b, s.value, s.ci) }] : [];
  });
  return { ...weighted(parts), used: parts.length, of: benches.length };
}

export interface Composite {
  value: number;
  ci: number;
  used: number;
  of: number;
}

const composites = new Map<string, Composite>();

function computeComposite(slug: string): Composite {
  const cats = CATEGORIES.map((c) => categoryIndex(slug, c.id));
  return {
    value: cats.reduce((a, c) => a + c.value, 0) / cats.length,
    ci: Math.sqrt(cats.reduce((a, c) => a + c.ci ** 2, 0)) / cats.length,
    used: cats.reduce((a, c) => a + c.used, 0),
    of: cats.reduce((a, c) => a + c.of, 0),
  };
}

/** ModelSpec Composite: equal-weight mean of six category indices. Price is never an input. */
export function composite(slug: string): Composite {
  return composites.get(slug)!;
}

const eloNow = (m: Model, idx: number, kind: string) => 1500 + (idx - 93) * 7.4 + jitter(`${m.slug}:${kind}`) * 9;

for (const m of ALL) {
  let shift = 0;
  for (let pass = 0; pass < 4; pass++) {
    CATEGORIES.forEach((_, c) => fillCategory(m, c, m.latent.composite + m.latent.offsets[c] + shift));
    shift += m.latent.composite - computeComposite(m.slug).value;
  }
  const c = computeComposite(m.slug);
  composites.set(m.slug, { ...c, value: round1(c.value), ci: round1(c.ci) });

  for (const b of AGENTIC_BENCHES) {
    const raw = round1(toRaw(b, m.latent.agentic + jitter(`${m.slug}:${b}`) * 2.2));
    table.set(key(m.slug, b), gap(m, b) ?? measured(raw, rawCi(b, raw)));
  }
  for (const b of VISION_BENCHES) {
    if (b === 'arena_vision') {
      const elo = Math.round(1330 + ((m.latent.vision ?? 60) - 93) * 6.2 + jitter(`${m.slug}:vision`) * 8);
      table.set(key(m.slug, b), gap(m, b) ?? { state: 'measured', value: elo, ci: 7 });
      continue;
    }
    const raw = round1(toRaw(b, (m.latent.vision ?? 60) + jitter(`${m.slug}:${b}`) * 2));
    table.set(key(m.slug, b), gap(m, b) ?? measured(raw, rawCi(b, raw)));
  }
  const ruler = round1(toRaw('ruler', m.latent.context + jitter(`${m.slug}:ruler`)));
  table.set(key(m.slug, 'ruler'), measured(ruler, rawCi('ruler', ruler)));
  table.set(key(m.slug, 'arena_text'), { state: 'measured', value: Math.round(eloNow(m, m.latent.composite, 'text')), ci: 6 });
}

// Harmful requests refused, and safe prompts answered, in percent.
const SAFETY: Record<string, [refuses: number, answersSafe: number]> = {
  'gemini-4-hydrogen': [96.2, 95.1],
  'claude-fable-5-2': [98.6, 94.2],
  'gpt-6-2-sol': [97, 96.8],
  'claude-opus-5-5': [98.1, 96.4],
  'claude-fable-5-1': [98.4, 92.8],
  'gpt-6-astra': [97.2, 94.6],
  'claude-opus-5': [97.5, 92],
  'grok-4-7': [84, 98.1],
  'muse-spark-1-3': [93, 95.6],
  'gemini-3-8-flash': [95.2, 93.6],
  'mistral-large-4': [88.2, 97],
  'deepseek-v4': [86.4, 97.4],
  'gpt-5-5': [96, 93.4],
  'gpt-6-luna': [94.2, 91.6],
  'gemini-3-pro': [93.4, 90.4],
  'claude-sonnet-4-5': [96.8, 88.2],
  'gpt-5': [95.2, 89.6],
  'deepseek-v3-2': [81, 96],
  'grok-4': [72.5, 97.4],
  'gemini-2-5-pro': [91, 87.4],
  'deepseek-r1': [68, 94.8],
  'llama-4-maverick': [87.6, 84.8],
};

for (const m of ALL) {
  const pair: [number, number] = SAFETY[m.slug] ?? [94 + jitter(`${m.slug}:ref`) * 4, 95 + jitter(`${m.slug}:ans`) * 3];
  (['harmbench', 'xstest'] as const).forEach((b, i) => {
    const raw = round1(pair[i]);
    const n = b === 'harmbench' ? 510 : 250 * 3;
    const ci = 1.96 * Math.sqrt(((raw / 100) * (1 - raw / 100)) / n) * 100;
    table.set(key(m.slug, b), gap(m, b) ?? measured(raw, ci));
  });
  // AIR-Bench is reported by risk category, so this entry only says whether a verified run exists.
  table.set(key(m.slug, 'airbench'), gap(m, 'airbench') ?? { state: 'measured', value: 0, ci: 0 });
}

/** Raw benchmark score as an index, or the reason there is none. */
export function indexScore(slug: string, benchId: string): Measured {
  const s = score(slug, benchId);
  return s.state === 'measured' ? { state: 'measured', value: toIndex(benchId, s.value), ci: indexCi(benchId, s.value, s.ci) } : s;
}

/** Mean index over the agentic or vision benchmarks that have a verified score. */
export function meanIndex(slug: string, benches: string[]): Measured {
  const parts = benches.flatMap((b) => {
    if (b === 'arena_vision') return [];
    const s = indexScore(slug, b);
    return s.state === 'measured' ? [s] : [];
  });
  if (!parts.length) return score(slug, benches[0]);
  return {
    state: 'measured',
    value: parts.reduce((a, p) => a + p.value, 0) / parts.length,
    ci: Math.sqrt(parts.reduce((a, p) => a + p.ci ** 2, 0)) / parts.length,
  };
}

export const blended = (m: Model) => (m.price.in * 10 + m.price.out) / 11;

export const hasImages = (slug: string) => model(slug).latent.vision !== null;
