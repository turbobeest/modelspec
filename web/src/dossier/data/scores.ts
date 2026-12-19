import { CATEGORIES, VISION_BENCHES } from './benchmarks';
import { LIVE } from './liveStore';
import { maybeModel } from './models';
import type { CategoryId, Measured, Model } from './types';

const VISION_SET = new Set(VISION_BENCHES);
const UNVERIFIED: Measured = { state: 'unverified' };
const TEXT_ONLY: Measured = { state: 'not_applicable', why: 'Text only. The benchmark needs image input.' };

let cachedScoresRef: Map<string, Map<string, Measured>> | null = null;
const compositeCache = new Map<string, Composite>();
const categoryCache = new Map<string, CategoryScore>();

function ensureCache() {
  if (cachedScoresRef !== LIVE.scoresBySlug) {
    cachedScoresRef = LIVE.scoresBySlug;
    compositeCache.clear();
    categoryCache.clear();
  }
}

export function hasImages(slug: string): boolean {
  const m = maybeModel(slug);
  if (!m) return false;
  if (!m.inputModalities.length) return true;
  return m.inputModalities.some((mod) => mod === 'image' || mod === 'vision');
}

export function score(slug: string, benchId: string): Measured {
  const recorded = LIVE.scoresBySlug.get(slug)?.get(benchId);
  if (recorded) return recorded;
  if (VISION_SET.has(benchId) && !hasImages(slug)) return TEXT_ONLY;
  return UNVERIFIED;
}

export function indexScore(slug: string, benchId: string): Measured {
  const s = score(slug, benchId);
  if (s.state !== 'measured') return s;
  if (benchId === 'arena_text' || benchId === 'arena_vision') {
    const norm = Math.max(0, Math.min(100, (s.value - 1100) / 4));
    return { state: 'measured', value: Math.round(norm * 10) / 10, ci: Math.round((s.ci / 4) * 10) / 10 };
  }
  return s;
}

export function indexCi(_benchId: string, _raw: number, ci: number): number {
  return ci;
}

export function weighted(parts: { value: number; ci: number }[]): { value: number; ci: number } {
  if (!parts.length) return { value: 0, ci: 0 };
  const value = parts.reduce((acc, p) => acc + p.value, 0) / parts.length;
  const ci = Math.hypot(...parts.map((p) => p.ci)) / parts.length;
  return { value: Math.round(value * 10) / 10, ci: Math.round(ci * 10) / 10 };
}

export function meanIndex(slug: string, benches: string[]): Measured {
  const parts: { value: number; ci: number }[] = [];
  for (const b of benches) {
    const s = indexScore(slug, b);
    if (s.state === 'measured') parts.push({ value: s.value, ci: s.ci });
  }
  if (!parts.length) return UNVERIFIED;
  const avg = weighted(parts);
  return { state: 'measured', value: avg.value, ci: avg.ci };
}

export interface CategoryScore {
  value: number;
  ci: number;
  hasData: boolean;
  measured: Measured;
  benches: { id: string; score: Measured }[];
}

export function categoryIndex(slug: string, category: CategoryId): CategoryScore {
  ensureCache();
  const key = `${slug}|${category}`;
  const hit = categoryCache.get(key);
  if (hit) return hit;
  const cat = CATEGORIES.find((c) => c.id === category)!;
  const benches = cat.benches.map((id) => ({ id, score: score(slug, id) }));
  const m = meanIndex(slug, cat.benches);
  const res: CategoryScore = {
    value: m.state === 'measured' ? m.value : 0,
    ci: m.state === 'measured' ? m.ci : 0,
    hasData: m.state === 'measured',
    measured: m,
    benches,
  };
  categoryCache.set(key, res);
  return res;
}

export interface Composite {
  value: number;
  ci: number;
  used: number;
  of: number;
}

/** Unweighted plain average of admitted category indices (MODEL-702 owner decision). */
export function composite(slug: string): Composite {
  ensureCache();
  const hit = compositeCache.get(slug);
  if (hit) return hit;
  const parts: { value: number; ci: number }[] = [];
  for (const cat of CATEGORIES) {
    const c = categoryIndex(slug, cat.id).measured;
    if (c.state === 'measured') parts.push({ value: c.value, ci: c.ci });
  }
  let res: Composite;
  if (!parts.length) {
    const slugScores = LIVE.scoresBySlug.get(slug);
    const anyPct: { value: number; ci: number }[] = [];
    if (slugScores) {
      for (const v of slugScores.values()) {
        if (v.state === 'measured' && v.value >= 0 && v.value <= 100) {
          anyPct.push({ value: v.value, ci: v.ci });
        }
      }
    }
    if (!anyPct.length) {
      res = { value: 0, ci: 0, used: 0, of: CATEGORIES.length };
    } else {
      const avg = weighted(anyPct);
      res = { value: avg.value, ci: avg.ci, used: 1, of: CATEGORIES.length };
    }
  } else {
    const avg = weighted(parts);
    res = { value: avg.value, ci: avg.ci, used: parts.length, of: CATEGORIES.length };
  }
  compositeCache.set(slug, res);
  return res;
}

/** Blended price per 1M tokens using /v1/decide DEFAULT_TASK_TOKENS (40k in : 4k out = 10:1). */
export function blended(m: Model): number {
  const { input_tokens: inTok, output_tokens: outTok } = LIVE.priceBlend;
  const total = inTok + outTok || 11;
  return (m.price.in * inTok + m.price.out * outTok) / total;
}
