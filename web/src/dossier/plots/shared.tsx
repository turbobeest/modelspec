import { rivalOf, type DossierCtx, type Shape } from '../context';
import { LABS } from '../data/models';
import { tied, type Estimate, type Standing } from '../data/rank';
import { blended, composite } from '../data/scores';
import type { Model } from '../data/types';
import { day, list, ordinal, pm, price, rankSpan, signed, usd } from '../lib/format';
import type { LegendItem } from '../plot/def';
import type { Box } from '../plot/measure';
import { Glyph, Halo } from '../plot/prims';
import { C } from '../plot/theme';
import { Move, useHovered, usePlot, type TipData } from '../plot/ui';

export type Role = 'focus' | 'rival' | 'tied' | 'listed' | 'simulated';

export interface Look {
  role: Role;
  color: string;
  shape: Shape;
  r: number;
  hollow: boolean;
}

/** One rule for how a model looks, used by every plot. */
export function look(ctx: DossierCtx, m: Model): Look {
  if (m.slug === ctx.focus.slug) return { role: 'focus', color: C.focus, shape: 'circle', r: 6.5, hollow: false };
  const rival = rivalOf(ctx, m.slug);
  if (rival) return { role: 'rival', color: rival.color, shape: rival.shape, r: 5.4, hollow: false };
  if (m.simulated) return { role: 'simulated', color: '#94A3B8', shape: 'circle', r: 4.6, hollow: true };
  if (ctx.tiedSlugs.has(m.slug)) return { role: 'tied', color: '#94A3B8', shape: 'circle', r: 4.8, hollow: false };
  return { role: 'listed', color: C.mute, shape: 'circle', r: 4.3, hollow: false };
}

export const labelColor = (role: Role): string => (role === 'focus' || role === 'rival' ? C.ink : role === 'tied' ? C.ink2 : C.ink3);

export function ModelMark({ ctx, m, x, y, scale = 1, showTie = true }: { ctx: DossierCtx; m: Model; x: number; y: number; scale?: number; showTie?: boolean }) {
  const hover = useHovered();
  const { live } = usePlot();
  const l = look(ctx, m);
  const r = l.r * scale;
  const on = hover === m.slug;
  return (
    <Move x={x} y={y}>
      {l.role === 'focus' && <Halo x={0} y={0} r={r * 6.2} color={C.focus} id={`f${Math.round(x)}${Math.round(y)}`} strength={0.55} />}
      {l.role === 'focus' && <circle r={r + 5} fill="none" stroke={C.focus} strokeWidth={1.5} opacity={0.95} />}
      {showTie && ctx.tiedSlugs.has(m.slug) && <circle r={r + 4} fill="none" stroke={C.focus} strokeWidth={1.2} opacity={0.75} />}
      {live && on && l.role !== 'focus' && <circle r={r + 7} fill="none" stroke={C.ink} strokeWidth={1.2} />}
      <g data-mark={m.short}>
        <Glyph shape={l.shape} r={r} fill={l.hollow ? '#0A0F19' : l.color} stroke={l.hollow ? l.color : '#0A0F19'} sw={l.hollow ? 1.3 : 2} dash={l.hollow ? '2.4 1.8' : undefined} />
      </g>
    </Move>
  );
}

const RANK: Record<Role, number> = { simulated: 0, listed: 1, tied: 2, rival: 3, focus: 4 };
/** Least important first. Labels are placed in the reverse of this order. */
export const byRole = (ctx: DossierCtx) => (a: Model, b: Model) => RANK[look(ctx, a).role] - RANK[look(ctx, b).role];

const LAYER: Record<Role, number> = { simulated: 0, listed: 1, tied: 2, focus: 3, rival: 4 };
/** Marks drawn last sit on top. The focus mark is the largest, so rivals go over it and both stay visible. */
export const byLayer = (ctx: DossierCtx) => (a: Model, b: Model) => LAYER[look(ctx, a).role] - LAYER[look(ctx, b).role];

export const markBox = (x: number, y: number, r: number): Box => ({ x: x - r, y: y - r, w: r * 2, h: r * 2 });

export interface LegendOptions {
  tie?: boolean;
  prior?: boolean;
  field?: string | false;
  extra?: LegendItem[];
}

export function modelLegend(ctx: DossierCtx, { tie = false, prior = false, field = 'Other listed models', extra = [] }: LegendOptions = {}): LegendItem[] {
  return [
    { kind: 'focus', label: ctx.focus.short },
    ...ctx.rivals.map((r): LegendItem => ({ kind: 'glyph', label: r.model.short, color: r.color, shape: r.shape })),
    ...(prior && ctx.prior ? [{ kind: 'line', label: `${ctx.prior.short}, prior version`, color: '#94A3B8', dash: true } as LegendItem] : []),
    ...(tie && ctx.tied.length ? [{ kind: 'ring', label: `Tied with ${ctx.focus.short}`, color: C.focus } as LegendItem] : []),
    ...(field ? [{ kind: 'glyph', label: field, color: C.mute, shape: 'circle' } as LegendItem] : []),
    ...(ctx.epoch === 'plus6' && field ? [{ kind: 'glyph', label: 'Simulated entrant', color: '#94A3B8', shape: 'circle', hollow: true } as LegendItem] : []),
    ...extra,
  ];
}

const TIE_NOTE = (name: string) => `The gap to ${name} is inside its own 95% interval, so the evidence does not separate them.`;
const SIM_NOTE = 'A placeholder for a model that does not exist. It is not a forecast.';

export function standingTip(ctx: DossierCtx, s: Standing): TipData {
  const m = s.model;
  const c = composite(m.slug);
  const isFocus = m.slug === ctx.focus.slug;
  const isTied = ctx.tiedSlugs.has(m.slug);
  return {
    title: m.name,
    sub: m.simulated ? 'Simulated entrant' : `${LABS[m.lab].name}, ${day(m.released)}`,
    rows: [
      { k: 'Composite', v: `${s.value.toFixed(1)} ${pm(s.ci)}`, tone: isFocus ? 'focus' : undefined },
      { k: 'Rank', v: `${s.rank} (${rankSpan(s.best, s.worst)}) of ${s.of}` },
      { k: 'Blended price', v: usd(s.blended) },
      { k: 'Input / output', v: `${price(m.price.in)} / ${price(m.price.out)}` },
      ...(isFocus ? [] : [{ k: `Against ${ctx.focus.short}`, v: isTied ? 'tied' : signed(s.value - ctx.me.value), tone: isTied ? ('focus' as const) : undefined }]),
      ...(c.used < c.of ? [{ k: 'Benchmarks used', v: `${c.used} of ${c.of}`, tone: 'bad' as const }] : []),
    ],
    note: m.simulated ? SIM_NOTE : isTied ? TIE_NOTE(ctx.focus.short) : undefined,
  };
}

/** A tooltip for one value in one plot, with the comparison to the focus model. */
export function valueTip(
  ctx: DossierCtx,
  m: Model,
  rows: TipData['rows'],
  compare?: { mine: Estimate; theirs: Estimate; unit?: string },
): TipData {
  const isFocus = m.slug === ctx.focus.slug;
  const isTied = compare && !isFocus && tied(compare.mine, compare.theirs);
  return {
    title: m.name,
    sub: m.simulated ? 'Simulated entrant' : `${LABS[m.lab].name}, ${usd(blended(m))} blended`,
    rows: [
      ...rows,
      ...(compare && !isFocus
        ? [{ k: `Against ${ctx.focus.short}`, v: isTied ? 'tied' : `${signed(compare.theirs.value - compare.mine.value)}${compare.unit ?? ''}`, tone: isTied ? ('focus' as const) : undefined }]
        : []),
    ],
    note: m.simulated ? SIM_NOTE : isTied ? TIE_NOTE(ctx.focus.short) : undefined,
  };
}

export const missingModels = (names: string[], what: string): string | null =>
  names.length ? `Not plotted: ${list(names)} ${names.length === 1 ? 'is' : 'are'} unverified on ${what}.` : null;

export const placeText = (p: { rank: number; of: number }) => `${ordinal(p.rank)} of ${p.of}`;
