import type { ReactNode } from 'react';
import type { DossierCtx } from '../context';
import { categoryPlace } from '../data/copy';
import { AGENTIC_BENCHES, bench, CATEGORIES, COMPOSITE_BENCHES, VISION_BENCHES } from '../data/benchmarks';
import { place } from '../data/rank';
import { categoryIndex, indexScore, meanIndex, score } from '../data/scores';
import type { Measured } from '../data/types';
import { MISSING, ordinal, pm, show, signed, word } from '../lib/format';
import type { BodyProps, PlotDef } from '../plot/def';
import { AxisLines, Glyph, MissingTag, Txt, Watermark } from '../plot/prims';
import { C } from '../plot/theme';
import { HitLayer, type Hit } from '../plot/ui';
import { modelLegend, valueTip } from './shared';

interface Spoke {
  id: string;
  label: string;
  /** Index from 0 to 100, or the reason it is missing. */
  index: (slug: string) => Measured;
  /** The value printed in the side table. */
  raw: (slug: string) => string;
  lo: number;
  hi: number;
}

const FLOOR = 60;

const toMeasured = (v: { value: number; ci: number }): Measured => ({ state: 'measured', ...v });

const CAPABILITY: Spoke[] = [
  ...CATEGORIES.map((c): Spoke => ({
    id: c.id,
    label: c.short,
    index: (slug) => toMeasured(categoryIndex(slug, c.id)),
    raw: (slug) => categoryIndex(slug, c.id).value.toFixed(1),
    lo: FLOOR,
    hi: 100,
  })),
  { id: 'agentic', label: 'Agentic', index: (slug) => meanIndex(slug, AGENTIC_BENCHES), raw: (slug) => show(meanIndex(slug, AGENTIC_BENCHES)), lo: FLOOR, hi: 100 },
  { id: 'context', label: 'Long context', index: (slug) => indexScore(slug, 'ruler'), raw: (slug) => show(indexScore(slug, 'ruler')), lo: FLOOR, hi: 100 },
];

const VISION: Spoke[] = VISION_BENCHES.map((b) => ({
  id: b,
  label: b === 'arena_vision' ? 'Arena vision' : bench(b).name,
  index: (slug) => (b === 'arena_vision' ? score(slug, b) : indexScore(slug, b)),
  raw: (slug) => show(score(slug, b), b === 'arena_vision' ? 0 : 1),
  lo: b === 'arena_vision' ? 1180 : FLOOR,
  hi: b === 'arena_vision' ? 1360 : 100,
}));

function RadarBody({ ctx, w, h, spokes }: BodyProps & { spokes: Spoke[] }) {
  const wide = w >= 640;
  const plotW = wide ? Math.min(w * 0.56, h * 1.25) : w;
  const cx = plotW / 2;
  const cy = h / 2 + 2;
  const R = Math.min(plotW / 2 - (w < 480 ? 62 : 86), h / 2 - 30);
  const n = spokes.length;
  const at = (i: number, t: number): [number, number] => {
    const a = -Math.PI / 2 + (i * 2 * Math.PI) / n;
    return [cx + Math.cos(a) * R * t, cy + Math.sin(a) * R * t];
  };
  const norm = (s: Spoke, v: number) => Math.max(0.02, Math.min(1.04, (v - s.lo) / (s.hi - s.lo)));
  const point = (i: number, slug: string): [number, number] | null => {
    const m = spokes[i].index(slug);
    return m.state === 'measured' ? at(i, norm(spokes[i], m.value)) : null;
  };
  /** Draws only between neighbouring axes that both have a value, so a gap stays a gap. */
  const outline = (slug: string) => {
    const pts = spokes.map((_, i) => point(i, slug));
    const whole = pts.every(Boolean);
    const line = pts.map((p, i) => {
      const next = pts[(i + 1) % n];
      return p && next ? `M${p[0].toFixed(1)} ${p[1].toFixed(1)}L${next[0].toFixed(1)} ${next[1].toFixed(1)}` : '';
    });
    const area = whole ? `M${pts.map((p) => `${p![0].toFixed(1)} ${p![1].toFixed(1)}`).join('L')}Z` : '';
    return { line: whole ? area : line.join(''), area };
  };
  const median = spokes.map((s, i) => {
    const vs = ctx.listed.flatMap((m) => {
      const v = s.index(m.slug);
      return v.state === 'measured' ? [v.value] : [];
    });
    vs.sort((a, b) => a - b);
    return at(i, norm(s, vs[Math.floor(vs.length / 2)]));
  });
  const ring = (t: number) => `M${spokes.map((_, i) => at(i, t).map((v) => v.toFixed(1)).join(' ')).join('L')}Z`;
  const mine = outline(ctx.focus.slug);
  const tableX = plotW + 18;
  const rowH = Math.min(46, (h - 40) / n);
  const tableTop = (h - rowH * n - 22) / 2 + 22;

  const hits: Hit[] = spokes.flatMap((s, i) =>
    [ctx.focus, ...ctx.rivals.map((r) => r.model)].flatMap((m) => {
      const p = point(i, m.slug);
      const v = s.index(m.slug);
      const f = s.index(ctx.focus.slug);
      if (!p || v.state !== 'measured') return [];
      return [{
        key: `${s.id}:${m.slug}`, slug: m.slug, x: p[0], y: p[1],
        tip: valueTip(ctx, m, [{ k: s.label, v: `${s.raw(m.slug)}${s.hi > 200 ? '' : ` ${pm(v.ci)}`}` }], f.state === 'measured' ? { mine: f, theirs: v } : undefined),
      }];
    }),
  );

  return (
    <g>
      <Watermark x={0} y={0} w={wide ? plotW : w} h={h - 2} />
      {[0.25, 0.5, 0.75, 1].map((t) => (
        <path key={t} d={ring(t)} fill="none" stroke={t === 1 ? '#2C3A51' : C.grid} />
      ))}
      {spokes.map((s, i) => {
        const [ex, ey] = at(i, 1);
        const gapHere = s.index(ctx.focus.slug).state !== 'measured';
        return <line key={s.id} x1={cx} y1={cy} x2={ex} y2={ey} stroke={gapHere ? C.bad : C.grid} strokeOpacity={gapHere ? 0.6 : 1} strokeDasharray={gapHere ? '3 3' : undefined} />;
      })}
      {spokes[0].hi === 100 &&
        [0.25, 0.5, 0.75].map((t) => (
          <Txt key={t} x={cx + 4} y={cy - R * t + 3.5} size={9.5} mono fill={C.mute} halo="#0A0F19">
            {Math.round(FLOOR + t * (100 - FLOOR))}
          </Txt>
        ))}
      <path d={`M${median.map((p) => `${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join('L')}Z`} fill={C.mute} fillOpacity={0.13} stroke={C.mute} strokeOpacity={0.7} strokeWidth={1} />
      {ctx.prior && <path d={outline(ctx.prior.slug).line} fill="none" stroke="#94A3B8" strokeWidth={1.4} strokeDasharray="4 3" />}
      {mine.area && <path d={mine.area} fill={C.focus} fillOpacity={0.1} />}
      {ctx.rivals.map((r) => (
        <path key={r.model.slug} d={outline(r.model.slug).line} fill="none" stroke={r.color} strokeWidth={1.6} strokeLinejoin="round" opacity={0.9} />
      ))}
      <path d={mine.line} fill="none" stroke={C.focus} strokeWidth={9} strokeOpacity={0.12} strokeLinejoin="round" />
      <path d={mine.line} fill="none" stroke={C.focus} strokeWidth={2.4} strokeLinejoin="round" />
      {spokes.map((s, i) => {
        const p = point(i, ctx.focus.slug);
        const [lx, ly] = at(i, 1);
        const a = -Math.PI / 2 + (i * 2 * Math.PI) / n;
        const side = Math.abs(Math.cos(a)) < 0.2 ? 'middle' : Math.cos(a) > 0 ? 'start' : 'end';
        const tx = lx + Math.cos(a) * 12;
        const ty = ly + Math.sin(a) * 14 + 4;
        const v = s.index(ctx.focus.slug);
        return (
          <g key={s.id}>
            {ctx.rivals.map((r) => {
              const q = point(i, r.model.slug);
              return q ? (
                <g key={r.model.slug} transform={`translate(${q[0].toFixed(1)} ${q[1].toFixed(1)})`}>
                  <Glyph shape={r.shape} r={3.6} fill={r.color} stroke="#0A0F19" sw={1.5} />
                </g>
              ) : null;
            })}
            {p && <circle cx={p[0]} cy={p[1]} r={4.6} fill={C.focus} stroke="#0A0F19" strokeWidth={1.8} />}
            <Txt x={tx} y={ty} size={w < 480 ? 10.5 : 12} weight={600} anchor={side} fill={v.state === 'measured' ? C.ink : '#FDA4B2'} narrow={w < 480}>
              {s.label}
            </Txt>
            {!wide && (
              <Txt x={tx} y={ty + 12} size={10} mono anchor={side} fill={C.ink3}>
                {v.state === 'measured' ? s.raw(ctx.focus.slug) : MISSING[v.state]}
              </Txt>
            )}
          </g>
        );
      })}
      <AxisLines box={{ x: 0, y: 0, w: wide ? plotW : w, h: h - 2 }} />
      {wide && <SideTable ctx={ctx} spokes={spokes} x={tableX} w={w - tableX} top={tableTop} rowH={rowH} />}
      <HitLayer label="Profile by axis" area={{ x: 0, y: 0, w: wide ? plotW : w, h: h - 4 }} reach={18} hits={hits} />
    </g>
  );
}

function SideTable({ ctx, spokes, x, w, top, rowH }: { ctx: DossierCtx; spokes: Spoke[]; x: number; w: number; top: number; rowH: number }) {
  const c = { score: x + w * 0.5, rank: x + w * 0.68, lead: x + w };
  const head = (px: number, text: string, anchor: 'start' | 'end'): ReactNode => (
    <Txt x={px} y={top - 9} size={11} weight={600} anchor={anchor} fill={C.ink2}>
      {text}
    </Txt>
  );
  return (
    <g>
      {head(x, 'Axis', 'start')}
      {head(c.score, ctx.focus.short, 'end')}
      {head(c.rank, 'Rank', 'end')}
      {head(c.lead, 'Gap to the leader', 'end')}
      {spokes.map((s, i) => {
        const y = top + i * rowH;
        const mid = y + rowH / 2 + 4;
        const entries = ctx.listed.flatMap((m) => {
          const v = s.index(m.slug);
          return v.state === 'measured' ? [{ slug: m.slug, name: m.short, value: v.value, ci: v.ci }] : [];
        });
        const p = place(entries, ctx.focus.slug);
        const mine = s.index(ctx.focus.slug);
        const lead = [...entries].sort((a, b) => b.value - a.value)[0];
        return (
          <g key={s.id}>
            <line x1={x} x2={x + w} y1={y} y2={y} stroke={C.line} />
            <Txt x={x} y={mid} size={12} fill={C.ink}>
              {s.label}
            </Txt>
            {mine.state === 'measured' ? (
              <>
                <Txt x={c.score} y={mid} size={12.5} mono weight={600} anchor="end" fill={C.ink}>
                  {s.raw(ctx.focus.slug)}
                </Txt>
                <Txt x={c.rank} y={mid} size={12} mono anchor="end" fill={C.ink2}>
                  {p ? `${p.rank}/${p.of}` : ''}
                </Txt>
                <Txt x={c.lead} y={mid - 5} size={11} mono anchor="end" fill={lead.slug === ctx.focus.slug ? '#34D399' : C.ink2}>
                  {lead.slug === ctx.focus.slug ? 'leads' : signed(mine.value - lead.value, s.hi > 200 ? 0 : 1)}
                </Txt>
                <Txt x={c.lead} y={mid + 8} size={10} anchor="end" fill={C.ink3} narrow>
                  {lead.slug === ctx.focus.slug ? 'the listed field' : lead.name}
                </Txt>
              </>
            ) : (
              <MissingTag x={c.score} y={mid - 4} text={MISSING[mine.state]} anchor="end" />
            )}
          </g>
        );
      })}
    </g>
  );
}

const radarTable = (spokes: Spoke[]) => (ctx: DossierCtx) => ({
  head: ['Axis', ctx.focus.short, ...(ctx.prior ? [ctx.prior.short] : []), ...ctx.rivals.map((r) => r.model.short)],
  rows: spokes.map((s) => [s.label, s.raw(ctx.focus.slug), ...(ctx.prior ? [s.raw(ctx.prior.slug)] : []), ...ctx.rivals.map((r) => s.raw(r.model.slug))]),
});

const radarHeight = (w: number) => (w < 640 ? Math.min(400, w * 1.04) : 440);

const FIELD = { kind: 'glyph', label: 'Median of listed models', color: C.mute2, shape: 'square' } as const;

export const capabilityRadar: PlotDef = {
  id: 'radar',
  tab: 'rank',
  label: 'Capability radar',
  title: (ctx) => {
    const ranks = CATEGORIES.map((c) => categoryPlace(ctx, c.id).rank);
    const top = ranks.filter((r) => r <= 3).length;
    const spread = Math.max(...ranks) - Math.min(...ranks);
    if (spread === 0) return `${ctx.focus.short} ranks ${ordinal(ranks[0])} in all six composite categories`;
    if (spread <= 4) return `${ctx.focus.short} has an even profile, with category ranks within ${word(spread)} ${spread === 1 ? 'place' : 'places'} of each other`;
    return top ? `${ctx.focus.short} is in the top three on ${word(top)} of six composite categories, with an uneven profile` : `${ctx.focus.short} has an uneven profile, with no category in the top three`;
  },
  subtitle: () => 'Eight axes on one 0 to 100 index, drawn from 60. The first six make up the composite. Agentic and long context are shown beside it and do not feed it.',
  credits: () => [...COMPOSITE_BENCHES, ...AGENTIC_BENCHES, 'ruler'],
  legend: (ctx) => modelLegend(ctx, { prior: true, field: false, extra: [FIELD] }),
  gaps: (ctx) => {
    const open = AGENTIC_BENCHES.filter((b) => score(ctx.focus.slug, b).state !== 'measured');
    return open.length ? `The agentic axis for ${ctx.focus.short} uses ${5 - open.length} of 5 benchmarks. ${open.map((b) => `${bench(b).name}: ${MISSING[score(ctx.focus.slug, b).state as 'unverified'].toLowerCase()}`).join('. ')}.` : null;
  },
  height: radarHeight,
  Body: (p) => <RadarBody {...p} spokes={CAPABILITY} />,
  table: radarTable(CAPABILITY),
};

export const visionRadar: PlotDef = {
  id: 'vision',
  tab: 'agentic',
  label: 'Multimodal radar',
  notApplicable: (ctx) => (score(ctx.focus.slug, 'mmmu_pro').state === 'not_applicable' ? `${ctx.focus.name} reads text only, so image benchmarks do not apply to it.` : null),
  title: (ctx) => {
    const entries = ctx.listed.flatMap((m) => {
      const v = score(m.slug, 'arena_vision');
      return v.state === 'measured' ? [{ slug: m.slug, value: v.value, ci: v.ci }] : [];
    });
    const p = place(entries, ctx.focus.slug);
    return p ? `${ctx.focus.short} ranks ${ordinal(p.rank)} of ${p.of} image-reading models by Arena vision rating` : `${ctx.focus.short} on five image benchmarks`;
  },
  subtitle: () => 'Four benchmarks on the 0 to 100 index, drawn from 60. Arena vision is an Elo rating, drawn from 1180 to 1360. The table gives raw scores.',
  credits: () => VISION_BENCHES,
  legend: (ctx) => modelLegend(ctx, { prior: true, field: false, extra: [FIELD] }),
  gaps: (ctx) => {
    const mine = VISION_BENCHES.filter((b) => score(ctx.focus.slug, b).state === 'unverified').map((b) => bench(b).name);
    const others = [...ctx.rivals.map((r) => r.model), ...(ctx.prior ? [ctx.prior] : [])].filter((m) => score(m.slug, 'mmmu_pro').state !== 'measured');
    const parts = [
      ...(mine.length ? [`${mine.join(', ')} is unverified for ${ctx.focus.short}, so its outline is open there.`] : []),
      ...others.map((m) => `${m.short} has no outline: ${score(m.slug, 'mmmu_pro').state === 'unverified' ? 'its image scores are unverified' : 'it reads text only'}.`),
    ];
    return parts.length ? parts.join(' ') : null;
  },
  height: radarHeight,
  Body: (p) => <RadarBody {...p} spokes={VISION} />,
  table: radarTable(VISION),
};
