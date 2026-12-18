import { rivalOf, type DossierCtx } from '../context';
import { categoryPlace, extremes } from '../data/copy';
import { bench, CATEGORIES, COMPOSITE_BENCHES } from '../data/benchmarks';
import { place, tied } from '../data/rank';
import { categoryIndex, score } from '../data/scores';
import type { Measured, Model } from '../data/types';
import { MISSING, ordinal, pm, rankSpan, show, signed } from '../lib/format';
import type { BodyProps, PlotDef } from '../plot/def';
import { AxisLines, Glyph, MissingTag, Txt, Watermark } from '../plot/prims';
import { linear } from '../plot/scale';
import { C } from '../plot/theme';
import { HitLayer, type Hit } from '../plot/ui';
import { modelLegend, valueTip } from './shared';

export const benchEntries = (ctx: DossierCtx, benchId: string) =>
  ctx.listed.flatMap((m) => {
    const s = score(m.slug, benchId);
    return s.state === 'measured' ? [{ slug: m.slug, model: m, value: s.value, ci: s.ci }] : [];
  });

/** A difference from the focus model, in colour and in sign. Ties say so in words. */
export function Delta({ x, y, mine, theirs, flip = false, anchor = 'end' }: { x: number; y: number; mine: Measured; theirs: Measured; flip?: boolean; anchor?: 'start' | 'end' }) {
  if (mine.state !== 'measured' || theirs.state !== 'measured') return null;
  const same = tied(mine, theirs);
  const d = (mine.value - theirs.value) * (flip ? -1 : 1);
  return (
    <Txt x={x} y={y} size={10.5} mono={!same} anchor={anchor} fill={same ? C.ink3 : d > 0 ? '#34D399' : '#FB7185'}>
      {same ? 'tied' : signed(d)}
    </Txt>
  );
}

const HEAD = 42;
const valueOr = (m: Measured, other: number) => (m.state === 'measured' ? m.value : other);

function columns(w: number) {
  const fixed = { cat: 122, name: 140, score: 90, rank: 70, prior: 80, rival: 100 };
  const strip = w - fixed.cat - fixed.name - fixed.score - fixed.rank - fixed.prior - fixed.rival * 3;
  let x = 0;
  const at = (width: number) => {
    const left = x;
    x += width;
    return { left, right: x, w: width };
  };
  return { cat: at(fixed.cat), name: at(fixed.name), strip: at(strip), score: at(fixed.score), rank: at(fixed.rank), prior: at(fixed.prior), rivals: [0, 1, 2].map(() => at(fixed.rival)) };
}

function Body({ ctx, w, h }: BodyProps) {
  const col = columns(w);
  const rowH = (h - HEAD - 6) / (CATEGORIES.length * 2);
  const { focus, prior } = ctx;
  const top = HEAD;
  const hits: Hit[] = [];

  const heads: [string, number, 'start' | 'end'][] = [
    ['Category', 12, 'start'],
    ['Benchmark', col.name.left, 'start'],
    ['Where the field sits', col.strip.left + 10, 'start'],
    [focus.short, col.score.right - 8, 'end'],
    ['Rank', col.rank.right - 8, 'end'],
  ];

  return (
    <g>
      <Watermark x={0} y={top} w={w} h={h - top - 2} />
      {heads.map(([label, x, anchor]) => (
        <Txt key={label} x={x} y={top - 12} size={11} weight={600} anchor={anchor} fill={C.ink2}>
          {label}
        </Txt>
      ))}
      <Txt x={col.prior.right - 8} y={top - 26} size={11} weight={600} anchor="end" fill={C.ink2}>
        Against
      </Txt>
      <Txt x={col.prior.right - 8} y={top - 12} size={11} weight={600} anchor="end" fill={C.ink2} narrow>
        {prior ? prior.short : 'prior version'}
      </Txt>
      {[0, 1, 2].map((slot) => {
        const r = ctx.rivals[slot];
        if (!r) return null;
        const c = col.rivals[slot];
        return (
          <g key={r.model.slug}>
            <g transform={`translate(${c.right - 8 - 4} ${top - 29})`}>
              <Glyph shape={r.shape} r={4.2} fill={r.color} sw={0} />
            </g>
            <Txt x={c.right - 8} y={top - 12} size={11} weight={600} anchor="end" fill={C.ink2} narrow>
              {r.model.short}
            </Txt>
          </g>
        );
      })}
      {CATEGORIES.map((cat, ci) => {
        const y0 = top + ci * rowH * 2;
        const idx = categoryIndex(focus.slug, cat.id);
        const p = categoryPlace(ctx, cat.id);
        return (
          <g key={cat.id}>
            {ci > 0 && <line x1={0} x2={w} y1={y0} y2={y0} stroke="#2C3A51" />}
            <Txt x={12} y={y0 + rowH * 0.62 + 2} size={12.5} weight={600} fill={C.ink}>
              {cat.short}
            </Txt>
            <Txt x={12} y={y0 + rowH * 0.62 + 18} size={11} mono fill={C.ink2}>
              {`${ordinal(p.rank)} of ${p.of}`}
            </Txt>
            <Txt x={12} y={y0 + rowH * 0.62 + 32} size={10} mono fill={C.ink3}>
              {`${idx.value.toFixed(1)} ${pm(idx.ci)}`}
            </Txt>
            {cat.benches.map((b, bi) => {
              const y = y0 + bi * rowH;
              const mid = y + rowH / 2;
              const entries = benchEntries(ctx, b);
              const mine = score(focus.slug, b);
              // The lowest quarter would squeeze the leaders together, so it is counted at the left edge instead.
              const values = entries.map((e) => e.value).sort((a, b) => a - b);
              const floor = Math.min(values[Math.floor(values.length * 0.26)], mine.state === 'measured' ? mine.value : Infinity, ...ctx.rivals.map((r) => valueOr(score(r.model.slug, b), Infinity)));
              const hi = values[values.length - 1];
              const pad = (hi - floor) * 0.06 || 1;
              const x = linear([floor - pad, hi + pad], [col.strip.left + 34, col.strip.right - 14]);
              const below = values.filter((v) => v < floor).length;
              const pl = place(entries, focus.slug);
              for (const e of entries.filter((v) => v.value >= floor))
                hits.push({
                  key: `${b}:${e.slug}`,
                  slug: e.slug,
                  x: x(e.value),
                  y: mid,
                  tip: valueTip(
                    ctx,
                    e.model,
                    [
                      { k: bench(b).name, v: `${e.value.toFixed(1)}% ${pm(e.ci)}` },
                      { k: 'Rank', v: `${place(entries, e.slug)!.rank} of ${entries.length}` },
                    ],
                    mine.state === 'measured' ? { mine, theirs: e, unit: ' pts' } : undefined,
                  ),
                });
              return (
                <g key={b}>
                  <Txt x={col.name.left} y={mid + 4} size={11.5} weight={500} fill={C.ink}>
                    {bench(b).name}
                  </Txt>
                  <line x1={col.strip.left + 34} x2={col.strip.right - 14} y1={mid} y2={mid} stroke="#2C3A51" />
                  {below > 0 && (
                    <Txt x={col.strip.left + 28} y={mid + 3.5} size={9.5} mono anchor="end" fill={C.mute}>
                      {`+${below}`}
                    </Txt>
                  )}
                  {entries
                    .filter((e) => e.value >= floor && e.slug !== focus.slug && !rivalOf(ctx, e.slug))
                    .map((e) => (
                      <line key={e.slug} x1={x(e.value)} x2={x(e.value)} y1={mid - 6} y2={mid + 6} stroke={e.model.simulated ? '#94A3B8' : C.mute} strokeWidth={1.5} strokeDasharray={e.model.simulated ? '2 1.6' : undefined} opacity={0.85} />
                    ))}
                  {ctx.rivals.map((r) => {
                    const s = score(r.model.slug, b);
                    return s.state === 'measured' ? (
                      <g key={r.model.slug} transform={`translate(${x(s.value)} ${mid})`}>
                        <Glyph shape={r.shape} r={4.4} fill={r.color} stroke="#0A0F19" sw={1.5} />
                      </g>
                    ) : null;
                  })}
                  {mine.state === 'measured' ? (
                    <>
                      <line x1={Math.max(col.strip.left + 34, x(mine.value - mine.ci))} x2={Math.min(col.strip.right - 4, x(mine.value + mine.ci))} y1={mid} y2={mid} stroke={C.focus} strokeWidth={2.5} strokeLinecap="round" opacity={0.8} />
                      <circle cx={x(mine.value)} cy={mid} r={5.6} fill={C.focus} stroke="#0A0F19" strokeWidth={2} />
                      <Txt x={col.score.right - 42} y={mid + 4} size={12.5} mono weight={600} anchor="end" fill={C.ink}>
                        {mine.value.toFixed(1)}
                      </Txt>
                      <Txt x={col.score.right - 8} y={mid + 4} size={10} mono anchor="end" fill={C.ink3}>
                        {pm(mine.ci)}
                      </Txt>
                    </>
                  ) : (
                    <MissingTag x={col.score.right - 8} y={mid} text={MISSING[mine.state]} anchor="end" />
                  )}
                  {pl && (
                    <>
                      <Txt x={col.rank.right - 8} y={mid - 1} size={12} mono weight={600} anchor="end" fill={C.ink}>
                        {pl.rank}
                      </Txt>
                      <Txt x={col.rank.right - 8} y={mid + 11} size={9.5} mono anchor="end" fill={C.ink3}>
                        {rankSpan(pl.best, pl.worst)}
                      </Txt>
                    </>
                  )}
                  {prior ? <Delta x={col.prior.right - 8} y={mid + 4} mine={mine} theirs={score(prior.slug, b)} /> : null}
                  {ctx.rivals.map((r, i) => (
                    <RivalCell key={r.model.slug} right={col.rivals[i].right - 8} mid={mid} mine={mine} m={r.model} benchId={b} />
                  ))}
                </g>
              );
            })}
          </g>
        );
      })}
      <AxisLines box={{ x: 0, y: top, w, h: h - top - 2 }} />
      <HitLayer label="Scores by benchmark" area={{ x: col.strip.left, y: top, w: col.strip.w, h: h - top - 4 }} reach={13} hits={hits} />
    </g>
  );
}

export function RivalCell({ right, mid, mine, m, benchId }: { right: number; mid: number; mine: Measured; m: Model; benchId: string }) {
  const s = score(m.slug, benchId);
  if (s.state !== 'measured') return <MissingTag x={right} y={mid} text={MISSING[s.state]} anchor="end" />;
  return (
    <>
      <Txt x={right - 40} y={mid + 4} size={11.5} mono anchor="end" fill={C.ink2}>
        {s.value.toFixed(1)}
      </Txt>
      <Delta x={right} y={mid + 4} mine={mine} theirs={s} />
    </>
  );
}

export const categoryTable: PlotDef = {
  id: 'categories',
  tab: 'rank',
  label: 'Category breakdown',
  title: (ctx) => {
    const { best, worst } = extremes(ctx);
    if (best.place.rank === worst.place.rank) return `${ctx.focus.short} ranks ${ordinal(best.place.rank)} in all six categories`;
    return `${ctx.focus.short} is strongest at ${best.label.toLowerCase()} (${ordinal(best.place.rank)}) and weakest at ${worst.label.toLowerCase()} (${ordinal(worst.place.rank)})`;
  },
  subtitle: (ctx) =>
    `Raw scores in percent with 95% intervals. Differences read as ${ctx.focus.short} minus the other model, in points. "Tied" means the interval includes zero. In the strips, +n counts models below the left edge.`,
  credits: () => COMPOSITE_BENCHES,
  legend: (ctx) => modelLegend(ctx),
  height: () => 470,
  minWidth: 940,
  Body,
  table: (ctx) => ({
    head: ['Category', 'Benchmark', ctx.focus.short, '±CI', 'Rank', ...(ctx.prior ? [ctx.prior.short] : []), ...ctx.rivals.map((r) => r.model.short)],
    rows: CATEGORIES.flatMap((c) =>
      c.benches.map((b) => {
        const mine = score(ctx.focus.slug, b);
        const p = place(benchEntries(ctx, b), ctx.focus.slug);
        return [c.label, bench(b).name, show(mine), mine.state === 'measured' ? pm(mine.ci) : '', p ? `${p.rank} of ${p.of}` : '', ...(ctx.prior ? [show(score(ctx.prior.slug, b))] : []), ...ctx.rivals.map((r) => show(score(r.model.slug, b)))];
      }),
    ),
  }),
};
