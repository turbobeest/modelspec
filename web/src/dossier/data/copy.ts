import type { DossierCtx } from '../context';
import { ordinal, rankSpan } from '../lib/format';
import { CATEGORIES } from './benchmarks';
import { LIVE } from './liveStore';
import { categoryIndex, composite } from './scores';
import type { CategoryId } from './types';

export interface Editorial {
  author: string;
  date: string;
  title: string;
  body: string[];
}

export function editorialFor(slug: string): Editorial | null {
  return LIVE.editorial.get(slug) ?? null;
}

export const EDITORIAL: Record<string, Editorial | null> = new Proxy({} as Record<string, Editorial | null>, {
  get(_target, prop: string) {
    return editorialFor(prop);
  },
});

export function categoryPlace(ctx: DossierCtx, category: CategoryId) {
  const entries = ctx.listed
    .map((m) => ({ slug: m.slug, m: categoryIndex(m.slug, category).measured }))
    .filter((x): x is { slug: string; m: { state: 'measured'; value: number; ci: number } } => x.m.state === 'measured');
  const mine = entries.find((e) => e.slug === ctx.focus.slug);
  if (!mine) return { rank: 0, of: entries.length, value: 0, ci: 0 };
  const ahead = entries.filter((e) => e.m.value > mine.m.value).length;
  return { rank: ahead + 1, of: entries.length, value: mine.m.value, ci: mine.m.ci };
}

export function extremes(ctx: DossierCtx) {
  const rows = CATEGORIES.map((c) => ({ ...c, place: categoryPlace(ctx, c.id) }));
  const measured = rows.filter((x) => x.place.rank > 0);
  const pool = measured.length ? measured : rows;
  const sorted = [...pool].sort((a, b) => a.place.rank - b.place.rank);
  return { best: sorted[0], worst: sorted[sorted.length - 1] };
}

export function standingLine(ctx: DossierCtx): string {
  const comp = composite(ctx.focus.slug);
  if (comp.used === 0) {
    return `${ctx.focus.name} has no composite benchmark scores recorded yet (${ctx.listed.length} models listed as of ${ctx.asOf}).`;
  }
  const tie = ctx.tied.length
    ? ` Statistically tied on evidence with ${ctx.tied.length} ${ctx.tied.length === 1 ? 'model' : 'models'}.`
    : '';
  return `${ordinal(ctx.me.rank)} of ${ctx.me.of} listed models (band ${rankSpan(ctx.me.best, ctx.me.worst)}), composite ${comp.value.toFixed(1)}.${tie}`;
}

export function shiftLine(ctx: DossierCtx): string {
  return `${ctx.listed.length} models listed as of ${ctx.asOf}.`;
}

export function synopsisFor(ctx: DossierCtx): string[] {
  const raw = LIVE.synopses.get(ctx.focus.slug);
  const lines: string[] = [];
  if (raw) lines.push(raw);
  else lines.push(`${ctx.focus.name} by ${ctx.focus.labName}, released ${ctx.focus.released} (${ctx.focus.weights} weights).`);
  lines.push(standingLine(ctx));
  return lines;
}
