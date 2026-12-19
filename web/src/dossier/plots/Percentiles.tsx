import type { DossierCtx } from '../context';
import { CATEGORIES, COMPOSITE_BENCHES } from '../data/benchmarks';
import { place } from '../data/rank';
import { categoryIndex, composite } from '../data/scores';
import type { Model } from '../data/types';
import { ordinal, pm } from '../lib/format';
import type { BodyProps, PlotDef } from '../plot/def';
import { Axes, Glyph, Txt, Watermark } from '../plot/prims';
import { linear, steps } from '../plot/scale';
import { C } from '../plot/theme';
import { HitLayer, type Hit } from '../plot/ui';
import { modelLegend, valueTip } from './shared';

interface Row {
  id: string;
  label: string;
  entries: { slug: string; model: Model; value: number; ci: number }[];
}

const rows = (ctx: DossierCtx): Row[] => [
  { id: 'composite', label: 'Composite', entries: ctx.listed.map((m) => ({ slug: m.slug, model: m, ...composite(m.slug) })) },
  ...CATEGORIES.map((c) => ({ id: c.id, label: c.short, entries: ctx.listed.map((m) => ({ slug: m.slug, model: m, ...categoryIndex(m.slug, c.id) })) })),
];

const placed = (ctx: DossierCtx) => rows(ctx).map((r) => ({ ...r, p: place(r.entries, ctx.focus.slug)! }));

function density(values: number[], xs: number[], bandwidth: number): number[] {
  return xs.map((x) => values.reduce((a, v) => a + Math.exp(-0.5 * ((x - v) / bandwidth) ** 2), 0) / values.length);
}

function Body({ ctx, w, h }: BodyProps) {
  const small = w < 560;
  const left = small ? 84 : 112;
  const right = small ? 52 : 118;
  const box = { x: left, y: 4, w: w - left - right, h: h - 4 - 42 };
  const data = placed(ctx);
  const x = linear([38, 102], [box.x, box.x + box.w]);
  const rowH = box.h / data.length;
  const xs = steps(38, 102, 0.75);
  const hits: Hit[] = [];
  return (
    <g>
      <Watermark {...box} />
      <Axes box={box} x={{ scale: x, ticks: steps(40, 100, 10), format: (v) => `${v}`, label: 'Index, 0 to 100' }} />
      {!small && (
        <Txt x={w} y={box.y + box.h + 18} anchor="end" size={11} fill={C.ink3}>
          Percentile
        </Txt>
      )}
      {data.map((r, i) => {
        const base = box.y + rowH * (i + 1) - 7;
        const d = density(r.entries.map((e) => e.value), xs, 2.5);
        const peak = Math.max(...d);
        const tall = rowH * (i === 0 ? 0.95 : 1.12);
        const y = (v: number) => base - (v / peak) * tall * 0.82;
        const path = `M${x(xs[0])} ${base}${xs.map((v, k) => `L${x(v).toFixed(1)} ${y(d[k]).toFixed(1)}`).join('')}L${x(xs[xs.length - 1])} ${base}Z`;
        const mine = r.entries.find((e) => e.slug === ctx.focus.slug)!;
        const id = `ridge-${r.id}`;
        // The share of the ridge the focus model is ahead of is filled, so the percentile can be read as an area.
        const cut = xs.filter((v) => v <= mine.value);
        const behind = `M${x(xs[0])} ${base}${cut.map((v, k) => `L${x(v).toFixed(1)} ${y(d[k]).toFixed(1)}`).join('')}L${x(mine.value).toFixed(1)} ${y(density(r.entries.map((e) => e.value), [mine.value], 2.5)[0]).toFixed(1)}V${base}Z`;
        for (const e of r.entries)
          hits.push({
            key: `${r.id}:${e.slug}`,
            slug: e.slug,
            x: x(e.value),
            y: base,
            tip: valueTip(ctx, e.model, [
              { k: r.label, v: `${e.value.toFixed(1)} ${pm(e.ci)}` },
              { k: 'Percentile', v: ordinal(place(r.entries, e.slug)!.percentile) },
            ], { mine, theirs: e }),
          });
        return (
          <g key={id}>
            <path d={path} fill="#1B2638" fillOpacity={0.82} stroke={C.mute} strokeWidth={1.2} />
            <path d={behind} fill={C.focus} fillOpacity={0.2} />
            {r.entries
              .filter((e) => e.slug !== ctx.focus.slug)
              .map((e) => (
                <line key={e.slug} x1={x(e.value)} x2={x(e.value)} y1={base - 5} y2={base + 2} stroke={e.model.simulated ? '#CBD5E1' : '#94A3B8'} strokeWidth={1.3} opacity={0.8} />
              ))}
            {ctx.rivals.map((rv) => {
              const e = r.entries.find((v) => v.slug === rv.model.slug)!;
              return (
                <g key={rv.model.slug} transform={`translate(${x(e.value).toFixed(1)} ${base - 2})`}>
                  <Glyph shape={rv.shape} r={4} fill={rv.color} stroke="#0A0F19" sw={1.5} />
                </g>
              );
            })}
            <line x1={x(mine.value)} x2={x(mine.value)} y1={base - tall * 0.86} y2={base} stroke={C.focus} strokeWidth={2} />
            <circle cx={x(mine.value)} cy={base - 2} r={5.4} fill={C.focus} stroke="#0A0F19" strokeWidth={2} />
            <Txt x={box.x - 12} y={base - rowH * 0.22} anchor="end" size={small ? 11 : 12.5} weight={i === 0 ? 700 : 500} fill={C.ink}>
              {r.label}
            </Txt>
            <Txt x={w} y={base - rowH * 0.22} anchor="end" size={small ? 13 : 17} mono weight={600} fill={C.ink}>
              {ordinal(r.p.percentile)}
            </Txt>
            {!small && (
              <Txt x={w} y={base - rowH * 0.22 + 13} anchor="end" size={10} mono fill={C.ink3}>
                {`rank ${r.p.rank} of ${r.p.of}`}
              </Txt>
            )}
          </g>
        );
      })}
      <HitLayer label="Distribution by category" area={{ ...box, h: box.h }} reach={16} hits={hits} />
    </g>
  );
}

export const percentiles: PlotDef = {
  id: 'percentiles',
  tab: 'rank',
  label: 'Percentiles',
  title: (ctx) => {
    const all = placed(ctx);
    const cats = all.slice(1).sort((a, b) => b.p.percentile - a.p.percentile);
    if (cats.every((c) => c.p.percentile === all[0].p.percentile)) return `${ctx.focus.short} is at the ${ordinal(all[0].p.percentile)} percentile overall and in every category`;
    return `${ctx.focus.short} is at the ${ordinal(all[0].p.percentile)} percentile overall, from the ${ordinal(cats[cats.length - 1].p.percentile)} in ${cats[cats.length - 1].label.toLowerCase()} to the ${ordinal(cats[0].p.percentile)} in ${cats[0].label.toLowerCase()}`;
  },
  subtitle: (ctx) => `Each ridge shows where all ${ctx.listed.length} listed models fall. The filled part is the share of the field behind ${ctx.focus.short}.`,
  credits: () => COMPOSITE_BENCHES,
  legend: (ctx) => modelLegend(ctx, { field: 'Other listed models (ticks)' }),
  height: (w) => (w < 560 ? 420 : 500),
  Body,
  table: (ctx) => ({
    head: ['Measure', 'Index', 'Percentile', 'Rank', 'Of'],
    rows: placed(ctx).map((r) => [r.label, r.entries.find((e) => e.slug === ctx.focus.slug)!.value.toFixed(1), ordinal(r.p.percentile), String(r.p.rank), String(r.p.of)]),
  }),
};
