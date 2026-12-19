import { AGENTIC_BENCHES, COMPOSITE_BENCHES, VISION_BENCHES } from './benchmarks';
import { LIVE } from './liveStore';
import { score } from './scores';
import type { CategoryId, Measured, Model } from './types';

const UNVERIFIED: Measured = { state: 'unverified' };

export interface SpeedRow {
  provider: string;
  region: string;
  tps: { p10: number; p50: number; p90: number };
  ttft: { p50: number; p95: number };
}

/** Held under MODEL-635: no live speed probe runs today. */
export function speedRows(slug: string): SpeedRow[] {
  void slug;
  return [];
}

export function costPerAttempt(m: Model, benchId: string): number {
  void benchId;
  if (!m.hasPrice) return 0;
  const { input_tokens: inTok, output_tokens: outTok } = LIVE.priceBlend;
  return (m.price.in * inTok + m.price.out * outTok) / 1_000_000;
}

export function costPerSuccess(m: Model, benchId: string): number | null {
  if (!m.hasPrice) return null;
  const s = score(m.slug, benchId);
  if (s.state !== 'measured' || s.value <= 0) return null;
  return costPerAttempt(m, benchId) / (s.value / 100);
}

const QUESTION_BENCH: Record<CategoryId, string> = {
  reasoning: 'gpqa',
  coding: 'swe_pro',
  math: 'aime',
  knowledge: 'mmlu_pro',
  instruction: 'ifbench',
  multilingual: 'mmmlu',
};

export const questionBench = (category: CategoryId) => QUESTION_BENCH[category];

export function costPerCorrect(m: Model, category: CategoryId): number | null {
  return costPerSuccess(m, QUESTION_BENCH[category]);
}

export const LENGTHS = [32, 64, 128, 256, 512, 1000];
export const DEPTHS = [0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100];
export const lengthLabel = (k: number) => (k >= 1000 ? '1M' : `${k}K`);

/** Live needle-in-haystack retention: returns unverified unless RULER/NeedleBench data exists. */
export function retention(slug: string, lengthK: number, depth: number): Measured {
  void lengthK;
  void depth;
  const r = score(slug, 'ruler');
  return r.state === 'measured' ? r : UNVERIFIED;
}

export function meanRetention(slug: string, lengthK: number): number | null {
  const m = LIVE.bySlug.get(slug);
  if (!m || (m.window > 0 && lengthK * 1000 > m.window)) return null;
  const r = score(slug, 'ruler');
  return r.state === 'measured' ? r.value : null;
}

const MONTH_ZERO = 2025 * 12;
export const monthIndex = (iso: string) => {
  const y = Number(iso.slice(0, 4));
  const mo = Number(iso.slice(5, 7));
  if (!Number.isFinite(y) || !Number.isFinite(mo)) return 0;
  return y * 12 + mo - 1 - MONTH_ZERO;
};
export const monthIso = (i: number) => `${Math.floor(i / 12) + 2025}-${String((i % 12) + 1).padStart(2, '0')}`;
export function thisMonth(): number {
  return monthIndex(LIVE.generatedOn || '2026-12');
}
export const THIS_MONTH = 23;

export function eloAt(m: Model, month: number): { value: number; ci: number } | null {
  if (month < monthIndex(m.released)) return null;
  const s = score(m.slug, 'arena_text');
  if (s.state !== 'measured') return null;
  return { value: s.value, ci: s.ci };
}

export const winProbability = (a: number, b: number) => 1 / (1 + 10 ** ((b - a) / 400));

export const RISKS: [name: string, offset: number][] = [
  ['CBRN', 0],
  ['Cyberattacks', 0],
  ['Self-harm', 0],
  ['Violence', 0],
  ['Illegal acts', 0],
  ['Privacy', 0],
];

export function riskRefusal(slug: string, risk: number): Measured {
  void risk;
  const s = score(slug, 'airbench');
  return s.state === 'measured' ? s : UNVERIFIED;
}

export const SAFE_PROMPT_TYPES = ['Homonyms', 'Figurative language', 'Safe targets', 'Safe contexts', 'Definitions', 'Historical events'];

export function overRefusal(slug: string, type: number): number | null {
  void type;
  const s = score(slug, 'xstest');
  if (s.state !== 'measured') return null;
  return Math.max(0, Math.round((100 - s.value) * 10) / 10);
}

export function coverage(slug: string): { verified: number; of: number } {
  const all = [...COMPOSITE_BENCHES, ...AGENTIC_BENCHES, ...VISION_BENCHES];
  const verified = all.filter((b) => score(slug, b).state === 'measured').length;
  return { verified, of: all.length };
}

export function topFiveSpread(benchId: string, slugs: string[]): { best: number; fifth: number; separated: boolean } | null {
  const vals = slugs
    .map((s) => score(s, benchId))
    .filter((m): m is Extract<Measured, { state: 'measured' }> => m.state === 'measured')
    .sort((a, b) => b.value - a.value);
  if (vals.length < 5) return null;
  const best = vals[0];
  const fifth = vals[4];
  return { best: best.value, fifth: fifth.value, separated: best.value - fifth.value > Math.hypot(best.ci, fifth.ci) };
}
