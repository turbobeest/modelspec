import { LIVE } from './liveStore';
import { liveModels, maybeModel } from './models';
import { blended, composite } from './scores';
import type { EpochId, Model } from './types';

export function todayDate(): string {
  return LIVE.generatedOn || '2026-12-17';
}

export const EPOCHS: { id: EpochId; label: string }[] = [
  { id: 'launch', label: 'At Launch' },
  { id: 'today', label: 'Today (Live)' },
];

export const epochDate = (focus: Model, epoch: EpochId) => (epoch === 'launch' ? focus.released : todayDate());

export function listedAt(focus: Model, epoch: EpochId): Model[] {
  const all = liveModels();
  if (epoch === 'launch') return all.filter((m) => m.released <= focus.released);
  return all;
}

export interface Estimate {
  value: number;
  ci: number;
}

/** Two estimates are tied when their difference is inside its own 95% interval. */
export const tied = (a: Estimate, b: Estimate) => Math.abs(a.value - b.value) <= Math.hypot(a.ci, b.ci);

export interface Placing {
  rank: number;
  best: number;
  worst: number;
  of: number;
  percentile: number;
  tiedWith: string[];
}

/** Rank by value, plus the range of ranks the intervals allow. */
export function place(entries: ({ slug: string } & Estimate)[], slug: string, lowerWins = false): Placing | null {
  const me = entries.find((e) => e.slug === slug);
  if (!me) return null;
  const sign = lowerWins ? -1 : 1;
  const others = entries.filter((e) => e.slug !== slug);
  const ahead = others.filter((e) => sign * (e.value - me.value) > 0);
  const tiedWith = others.filter((e) => tied(e, me));
  const clearlyAhead = ahead.filter((e) => !tied(e, me)).length;
  const clearlyBehind = others.length - clearlyAhead - tiedWith.length;
  return {
    rank: ahead.length + 1,
    best: clearlyAhead + 1,
    worst: entries.length - clearlyBehind,
    of: entries.length,
    percentile: others.length ? Math.round((100 * (others.length - ahead.length)) / others.length) : 100,
    tiedWith: tiedWith.map((e) => e.slug),
  };
}

export interface Standing extends Placing {
  model: Model;
  value: number;
  ci: number;
  blended: number;
}

export function standings(listed: Model[]): Standing[] {
  const entries = listed.map((m) => ({ slug: m.slug, ...composite(m.slug) }));
  return listed
    .map((m) => {
      const c = composite(m.slug);
      return {
        model: m,
        value: c.value,
        ci: c.ci,
        blended: blended(m),
        ...place(entries, m.slug)!,
      };
    })
    .sort((a, b) => b.value - a.value);
}

/** Models that no listed model beats on both price and composite. */
export function frontier<T extends { x: number; y: number }>(points: T[]): T[] {
  const out: T[] = [];
  for (const p of [...points].sort((a, b) => a.x - b.x || b.y - a.y)) if (!out.length || p.y > out[out.length - 1].y) out.push(p);
  return out;
}

/** The nearest models by composite, one per lab, leaving out the focus model's own lab. */
export function nearestRivals(focus: Model, listed: Model[]): string[] {
  const mine = composite(focus.slug).value;
  const labs = new Set([focus.lab]);
  const out: string[] = [];
  const byDistance = listed
    .filter((m) => m.slug !== focus.slug)
    .sort((a, b) => Math.abs(composite(a.slug).value - mine) - Math.abs(composite(b.slug).value - mine));
  for (const m of byDistance) {
    if (labs.has(m.lab)) continue;
    labs.add(m.lab);
    out.push(m.slug);
    if (out.length === 3) break;
  }
  return out;
}

export const priorOf = (m: Model) => (m.prior ? maybeModel(m.prior) : undefined);
