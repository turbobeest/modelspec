import { LIVE } from './liveStore';
import { liveModels, maybeModel } from './models';
import { blended, composite } from './scores';
import type { CohortId, EpochId, Model } from './types';

export function todayDate(): string {
  return LIVE.generatedOn || '2026-12-17';
}

export const EPOCHS: { id: EpochId; label: string }[] = [
  { id: 'launch', label: 'At Launch' },
  { id: 'today', label: 'Today (Live)' },
];

export const COHORTS: { id: CohortId; label: string }[] = [
  { id: 'frontier', label: 'Frontier' },
  { id: 'recent', label: 'Recent 18m' },
  { id: 'all', label: 'All Scored' },
];

export const epochDate = (focus: Model, epoch: EpochId) => (epoch === 'launch' ? focus.released : todayDate());

export function listedAt(
  focus: Model,
  epoch: EpochId,
  cohort: CohortId = 'frontier',
  extraSlugs?: Iterable<string>,
): Model[] {
  const all = liveModels();
  const pinned = new Set<string>(extraSlugs ?? []);
  const byEpoch =
    epoch === 'launch' && focus.released
      ? all.filter((m) => m.slug === focus.slug || m.slug === focus.prior || (Boolean(m.released) && m.released <= focus.released))
      : all;
  const scored = byEpoch.filter(
    (m) => composite(m.slug).used > 0 || m.slug === focus.slug || m.slug === focus.prior || pinned.has(m.slug),
  );

  if (cohort === 'all') return scored.length ? scored : byEpoch;

  if (cohort === 'recent') {
    const refYear = Number((todayDate() || '2026-12').slice(0, 4));
    const refMonth = Number((todayDate() || '2026-12').slice(5, 7));
    const cutoffMonths = refYear * 12 + refMonth - 18;
    const cutoffIso = `${Math.floor((cutoffMonths - 1) / 12)}-${String(((cutoffMonths - 1) % 12) + 1).padStart(2, '0')}-01`;
    const recent = scored.filter(
      (m) => m.slug === focus.slug || m.slug === focus.prior || pinned.has(m.slug) || (Boolean(m.released) && m.released >= cutoffIso),
    );
    return recent.length >= 6 ? recent : scored;
  }

  // 'frontier': focus + prior + pinned rivals + Pareto-frontier priced models + top-2 per lab (top 80) + top scored fill to 40.
  const keep = new Set<string>([focus.slug, ...pinned]);
  if (focus.prior) keep.add(focus.prior);

  const ranked = [...scored].sort((a, b) => composite(b.slug).value - composite(a.slug).value);
  const priced = ranked.filter((m) => m.hasPrice && blended(m) > 0 && composite(m.slug).value > 0);
  for (const p of frontier(priced.map((m) => ({ x: blended(m), y: composite(m.slug).value, slug: m.slug })))) {
    keep.add(p.slug);
  }
  // Ensure top 2 per lab among top 80 so every major lab is represented cleanly.
  const labCount = new Map<string, number>();
  for (const m of ranked.slice(0, 80)) {
    const n = labCount.get(m.lab) ?? 0;
    if (n < 2) {
      keep.add(m.slug);
      labCount.set(m.lab, n + 1);
    }
  }
  for (const m of ranked) {
    if (keep.size >= 40) break;
    keep.add(m.slug);
  }
  return scored.filter((m) => keep.has(m.slug));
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

/** Fast O(N log N) sorted standings with bounded local interval tie checks. */
export function standings(listed: Model[]): Standing[] {
  const rows = listed
    .map((m) => {
      const c = composite(m.slug);
      return { model: m, value: c.value, ci: c.ci, blended: blended(m) };
    })
    .sort((a, b) => b.value - a.value);

  const n = rows.length;
  // Exact upper bound for tied(): Math.hypot(a.ci, b.ci) <= Math.SQRT2 * maxCi, with rows sorted descending by value.
  const maxCi = rows.reduce((mx, r) => Math.max(mx, r.ci), 0);
  const maxBand = Math.SQRT2 * maxCi;

  return rows.map((me, i) => {
    // Count strictly ahead (handles equal values cleanly).
    let ahead = i;
    while (ahead > 0 && rows[ahead - 1].value === me.value) ahead--;

    let clearlyAhead = 0;
    let clearlyBehind = 0;
    const tiedWith: string[] = [];

    if (maxBand === 0) {
      clearlyAhead = ahead;
      let eqEnd = i;
      while (eqEnd + 1 < n && rows[eqEnd + 1].value === me.value) eqEnd++;
      clearlyBehind = n - 1 - eqEnd;
      for (let j = ahead; j <= eqEnd; j++) {
        if (j !== i) tiedWith.push(rows[j].model.slug);
      }
    } else {
      let lo = i;
      while (lo > 0 && rows[lo - 1].value - me.value <= maxBand) lo--;
      let hi = i;
      while (hi + 1 < n && me.value - rows[hi + 1].value <= maxBand) hi++;
      clearlyAhead = lo;
      clearlyBehind = n - 1 - hi;
      for (let j = lo; j <= hi; j++) {
        if (j === i) continue;
        const other = rows[j];
        if (tied(other, me)) {
          tiedWith.push(other.model.slug);
        } else if (other.value > me.value) {
          clearlyAhead++;
        } else {
          clearlyBehind++;
        }
      }
    }

    return {
      ...me,
      rank: ahead + 1,
      best: clearlyAhead + 1,
      worst: n - clearlyBehind,
      of: n,
      percentile: n > 1 ? Math.round((100 * (n - 1 - ahead)) / (n - 1)) : 100,
      tiedWith,
    };
  });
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
    .filter((m) => m.slug !== focus.slug && composite(m.slug).used > 0)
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
