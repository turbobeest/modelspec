import { rivalOf, type DossierCtx } from '../context';
import { bench, COMPOSITE_BENCHES } from '../data/benchmarks';
import { eloAt, monthIndex, monthIso, THIS_MONTH, topFiveSpread } from '../data/extras';
import { LABS } from '../data/models';
import { standings, TODAY, type Standing } from '../data/rank';
import { score } from '../data/scores';
import type { Model } from '../data/types';
import { day, list, monthYear, plural, pm, word } from '../lib/format';
import type { BodyProps, PlotDef } from '../plot/def';
import { placeLabels, textWidth, yLabelBox, type Box } from '../plot/measure';
import { Axes, Glyph, Labels, Txt, Watermark } from '../plot/prims';
import { clamp, linear, steps, time, type Scale } from '../plot/scale';
import { C } from '../plot/theme';
import { HitLayer, type Hit } from '../plot/ui';
import { stairBoxes, staircase } from './Pareto';
import { byLayer, labelColor, look, markBox, ModelMark, modelLegend, standingTip, valueTip } from './shared';

const START = '2025-01-01';
const endOf = (ctx: DossierCtx) => (ctx.epoch === 'plus6' ? '2027-07-01' : '2027-01-10');

function quarterTicks(ctx: DossierCtx, small: boolean): number[] {
  const last = ctx.epoch === 'plus6' ? 30 : 24;
  return steps(0, last, small ? 6 : 3).map((m) => time(monthIso(m)));
}
const tickLabel = (t: number) => {
  const iso = new Date(t).toISOString();
  return iso.slice(5, 7) === '01' ? iso.slice(0, 4) : monthYear(iso).slice(0, 3);
};

/** Shades the part of the time axis that has not happened, and says what it is. */
function AfterLine({ x, box, at, text }: { x: Scale; box: Box; at: string; text: string }) {
  const left = x(time(at));
  if (left >= box.x + box.w - 2) return null;
  return (
    <g>
      <rect x={left} y={box.y} width={box.x + box.w - left} height={box.h} fill="#E8EEF8" fillOpacity={0.03} />
      <line x1={left} x2={left} y1={box.y} y2={box.y + box.h} stroke={C.ink3} strokeDasharray="3 4" />
      <Txt x={left - 6} y={box.y + box.h - 10} anchor="end" size={10.5} fill={C.ink3} halo="#0A0F19">
        {text}
      </Txt>
    </g>
  );
}

const releaseBest = (ctx: DossierCtx): Standing[] => {
  const out: Standing[] = [];
  for (const s of [...ctx.standings].sort((a, b) => a.model.released.localeCompare(b.model.released) || b.value - a.value))
    if (!out.length || s.value > out[out.length - 1].value) out.push(s);
  return out;
};

const labLine = (ctx: DossierCtx) => ctx.standings.filter((s) => s.model.lab === ctx.focus.lab).sort((a, b) => a.model.released.localeCompare(b.model.released));

const alongLine = (pts: [number, number][]): Box[] =>
  pts.slice(1).flatMap(([x2, y2], i) => {
    const [x1, y1] = pts[i];
    const n = Math.max(1, Math.round(Math.hypot(x2 - x1, y2 - y1) / 7));
    return steps(0, n, 1).map((k) => markBox(x1 + ((x2 - x1) * k) / n, y1 + ((y2 - y1) * k) / n, 1.5));
  });

function TrajectoryBody({ ctx, w, h }: BodyProps) {
  const small = w < 560;
  const box = { x: 34, y: 2, w: w - 34 - 10, h: h - 2 - 30 };
  const x = linear([time(START), time(endOf(ctx))], [box.x, box.x + box.w]);
  const y = linear([46, 100], [box.y + box.h, box.y]);
  const px = (s: Standing) => x(time(s.model.released));
  const best = releaseBest(ctx);
  const bestPts = best.map((s) => ({ x: px(s), y: y(s.value) }));
  const right = x(time(ctx.asOf));
  const lab = labLine(ctx);
  const labPath = `M${lab.map((s) => `${px(s).toFixed(1)} ${y(s.value).toFixed(1)}`).join('L')}`;
  const bestSlugs = new Set(best.map((s) => s.model.slug));
  const compared = (s: Standing) => ['focus', 'rival'].includes(look(ctx, s.model).role);
  const strong = (s: Standing) => compared(s) || s.model.lab === ctx.focus.lab;
  const turn = (s: Standing) => (s.model.slug === ctx.focus.slug ? 4 : compared(s) ? 3 : strong(s) ? 2 : bestSlugs.has(s.model.slug) ? 1 : 0);
  const order = [...ctx.standings].sort((a, b) => turn(b) - turn(a) || b.value - a.value);
  const labels = placeLabels(
    order.map((s) => ({
      key: s.model.slug,
      text: s.model.short,
      x: px(s),
      y: y(s.value),
      r: look(ctx, s.model).r + (s.model.slug === ctx.focus.slug ? 6 : 1),
      size: s.model.slug === ctx.focus.slug ? 13 : strong(s) ? 11 : 10.5,
      weight: s.model.slug === ctx.focus.slug ? 700 : strong(s) ? 600 : 400,
      required: compared(s) && !small,
    })),
    [yLabelBox(box, 'ModelSpec Composite'), ...ctx.standings.map((s) => markBox(px(s), y(s.value), look(ctx, s.model).r + 2)), ...stairBoxes(bestPts, right), ...alongLine(lab.map((s) => [px(s), y(s.value)]))],
    box,
    small,
  );
  return (
    <g>
      <Watermark {...box} />
      <Axes box={box} x={{ scale: x, ticks: quarterTicks(ctx, small), format: tickLabel }} y={{ scale: y, ticks: steps(50, 100, 10), format: (v) => `${v}`, label: 'ModelSpec Composite' }} />
      {ctx.epoch === 'plus6' && <AfterLine x={x} box={box} at={TODAY} text="Simulated after 17 Dec 2026" />}
      {ctx.epoch === 'launch' && <AfterLine x={x} box={box} at={ctx.asOf} text={`Launch, ${day(ctx.asOf)}`} />}
      <path d={staircase(bestPts, right)} fill="none" stroke={C.good} strokeWidth={9} strokeOpacity={0.1} strokeLinejoin="round" />
      <path d={staircase(bestPts, right)} fill="none" stroke={C.good} strokeWidth={2} strokeLinejoin="round" />
      <path d={labPath} fill="none" stroke={C.focus} strokeWidth={2} strokeLinejoin="round" opacity={0.85} />
      {[...ctx.standings]
        .sort((a, b) => byLayer(ctx)(a.model, b.model))
        .map((s) => (
          <ModelMark key={s.model.slug} ctx={ctx} m={s.model} x={px(s)} y={y(s.value)} showTie={false} />
        ))}
      {lab
        .filter((s) => s.model.slug !== ctx.focus.slug && !rivalOf(ctx, s.model.slug))
        .map((s) => (
          <circle key={s.model.slug} cx={px(s)} cy={y(s.value)} r={4.6} fill="#0A0F19" stroke={C.focus} strokeWidth={2} />
        ))}
      <Labels labels={labels} color={(k) => (ctx.standings.some((s) => s.model.slug === k && strong(s)) ? C.ink : labelColor('listed'))} />
      <HitLayer label="Composite by release date" area={box} hits={ctx.standings.map((s) => ({ key: s.model.slug, slug: s.model.slug, x: px(s), y: y(s.value), tip: standingTip(ctx, s) }))} />
    </g>
  );
}

function releaseDayGap(ctx: DossierCtx): number {
  const then = standings(ctx.listed.filter((m) => m.released <= ctx.focus.released));
  const mine = then.find((s) => s.model.slug === ctx.focus.slug)!;
  const rest = then.filter((s) => s.model.slug !== ctx.focus.slug);
  return mine.value - Math.max(...rest.map((s) => s.value));
}

export const trajectory: PlotDef = {
  id: 'trajectory',
  tab: 'progress',
  label: 'Frontier trajectory',
  title: (ctx) => {
    const best = releaseBest(ctx);
    const months = monthIndex(ctx.asOf) - monthIndex(best[0].model.released);
    const d = releaseDayGap(ctx);
    const own = d > 0 ? `${ctx.focus.short} led it on release day` : `${ctx.focus.short} arrived ${Math.abs(d).toFixed(1)} points behind it`;
    return `The frontier rose ${Math.round(best[best.length - 1].value - best[0].value)} points in ${months} months, and ${own}`;
  },
  subtitle: (ctx) => `Every listed model by release date. The green line is the best composite available on each day. The blue line joins ${LABS[ctx.focus.lab].name} releases in order.`,
  credits: () => COMPOSITE_BENCHES,
  legend: (ctx) =>
    modelLegend(ctx, {
      extra: [
        { kind: 'line', label: 'Best available', color: C.good },
        { kind: 'line', label: `${LABS[ctx.focus.lab].name} releases`, color: C.focus },
      ],
    }),
  height: (w) => (w < 560 ? 360 : clamp(w * 0.46, 410, 480)),
  Body: TrajectoryBody,
  table: (ctx) => ({
    head: ['Released', 'Model', 'Lab', 'Composite', 'Set the frontier'],
    rows: [...ctx.standings].sort((a, b) => a.model.released.localeCompare(b.model.released)).map((s) => [s.model.released, s.model.name, LABS[s.model.lab].name, s.value.toFixed(1), releaseBest(ctx).some((b) => b.model.slug === s.model.slug) ? 'yes' : '']),
  }),
};

// ---------- arena ----------

const lastMonth = (ctx: DossierCtx) => monthIndex(ctx.asOf);

function series(ctx: DossierCtx, m: Model) {
  const from = monthIndex(m.released);
  return steps(from, lastMonth(ctx), 1).flatMap((i) => {
    const e = eloAt(m, i);
    return e ? [{ month: i, ...e }] : [];
  });
}

/** Moves end labels apart so each stays readable, keeps their order, and stays inside the plot. */
function spread(items: { key: string; y: number }[], gap: number, lo: number, hi: number): Map<string, number> {
  const s = [...items].sort((a, b) => a.y - b.y).map((i) => ({ ...i }));
  for (let pass = 0; pass < 60; pass++) {
    for (let i = 1; i < s.length; i++) {
      const d = gap - (s[i].y - s[i - 1].y);
      if (d > 0) {
        s[i].y += d / 2;
        s[i - 1].y -= d / 2;
      }
    }
    if (s.length) {
      s[0].y = Math.max(lo, s[0].y);
      s[s.length - 1].y = Math.min(hi, s[s.length - 1].y);
    }
  }
  for (let i = 1; i < s.length; i++) s[i].y = Math.max(s[i].y, s[i - 1].y + gap);
  return new Map(s.map((i) => [i.key, i.y]));
}

function ArenaBody({ ctx, w, h }: BodyProps) {
  const small = w < 560;
  const right = small ? 84 : 152;
  const box = { x: 40, y: 2, w: w - 40 - right, h: h - 2 - 30 };
  const end = ctx.epoch === 'plus6' ? 29 : THIS_MONTH;
  const x = linear([0, end + 0.15], [box.x, box.x + box.w]);
  const all = ctx.listed.map((m) => ({ m, pts: series(ctx, m) }));
  const values = all.flatMap((s) => s.pts.map((p) => p.value));
  const lo = Math.floor((Math.min(...values) - 14) / 20) * 20;
  const hi = Math.ceil((Math.max(...values) + 14) / 20) * 20;
  const y = linear([lo, hi], [box.y + box.h, box.y]);
  const path = (pts: { month: number; value: number }[]) => `M${pts.map((p) => `${x(p.month).toFixed(1)} ${y(p.value).toFixed(1)}`).join('L')}`;
  const mine = all.find((s) => s.m.slug === ctx.focus.slug)!;
  const heavy = [...ctx.rivals.map((r) => all.find((s) => s.m.slug === r.model.slug)!), mine];
  const prior = ctx.prior && !rivalOf(ctx, ctx.prior.slug) ? all.find((s) => s.m.slug === ctx.prior!.slug) : undefined;
  const ends = [...heavy, ...(prior ? [prior] : [])].map((s) => ({ key: s.m.slug, y: y(s.pts[s.pts.length - 1].value) }));
  const labelY = spread(ends, 25, box.y + 8, box.y + box.h - 8);
  const band = `M${mine.pts.map((p) => `${x(p.month).toFixed(1)} ${y(p.value + p.ci).toFixed(1)}`).join('L')}L${[...mine.pts].reverse().map((p) => `${x(p.month).toFixed(1)} ${y(p.value - p.ci).toFixed(1)}`).join('L')}Z`;
  const hits: Hit[] = all.flatMap(({ m, pts }) =>
    pts.map((p) => ({
      key: `${m.slug}:${p.month}`,
      slug: m.slug,
      x: x(p.month),
      y: y(p.value),
      tip: valueTip(ctx, m, [{ k: monthYear(monthIso(p.month)), v: `${p.value} ${pm(p.ci, 0)}` }]),
    })),
  );
  return (
    <g>
      <Watermark {...box} />
      <Axes
        box={box}
        x={{ scale: x, ticks: steps(0, end, small ? 6 : 3), format: (i) => (i % 12 === 0 ? monthIso(i).slice(0, 4) : monthYear(monthIso(i)).slice(0, 3)) }}
        y={{ scale: y, ticks: steps(Math.ceil(lo / 50) * 50, hi, 50), format: (v) => `${v}`, label: 'Arena text Elo' }}
      />
      {ctx.epoch === 'plus6' && (
        <g>
          <rect x={x(THIS_MONTH)} y={box.y} width={box.x + box.w - x(THIS_MONTH)} height={box.h} fill="#E8EEF8" fillOpacity={0.03} />
          <line x1={x(THIS_MONTH)} x2={x(THIS_MONTH)} y1={box.y} y2={box.y + box.h} stroke={C.ink3} strokeDasharray="3 4" />
          <Txt x={x(THIS_MONTH) - 6} y={box.y + box.h - 10} anchor="end" size={10.5} fill={C.ink3} halo="#0A0F19">
            Simulated after Dec 2026
          </Txt>
        </g>
      )}
      {all
        .filter((s) => !heavy.includes(s) && s !== prior)
        .map(({ m, pts }) => (
          <g key={m.slug}>
            <path d={path(pts)} fill="none" stroke={m.simulated ? '#94A3B8' : C.mute} strokeWidth={1.3} strokeOpacity={m.simulated ? 0.8 : 0.55} strokeDasharray={m.simulated ? '3 3' : undefined} strokeLinejoin="round" />
            <circle cx={x(pts[0].month)} cy={y(pts[0].value)} r={2.6} fill={C.mute} />
          </g>
        ))}
      {prior && <path d={path(prior.pts)} fill="none" stroke="#94A3B8" strokeWidth={1.6} strokeDasharray="4 3" />}
      {mine.pts.length > 1 && <path d={band} fill={C.focus} fillOpacity={0.14} />}
      {heavy.map(({ m, pts }) => {
        const l = look(ctx, m);
        const isFocus = l.role === 'focus';
        return (
          <g key={m.slug}>
            {isFocus && <path d={path(pts)} fill="none" stroke={C.focus} strokeWidth={8} strokeOpacity={0.14} strokeLinejoin="round" strokeLinecap="round" />}
            <path d={path(pts)} fill="none" stroke={l.color} strokeWidth={isFocus ? 2.6 : 2} strokeLinejoin="round" strokeLinecap="round" />
            <g transform={`translate(${x(pts[0].month).toFixed(1)} ${y(pts[0].value).toFixed(1)})`}>
              <Glyph shape={l.shape} r={isFocus ? 4.6 : 4} fill={l.color} stroke="#0A0F19" sw={1.5} />
            </g>
          </g>
        );
      })}
      {[...heavy, ...(prior ? [prior] : [])].map(({ m, pts }) => {
        const last = pts[pts.length - 1];
        const ly = labelY.get(m.slug)!;
        const l = look(ctx, m);
        const isPrior = m.slug === prior?.m.slug;
        const ex = x(last.month);
        return (
          <g key={m.slug}>
            <path d={`M${ex + 4} ${y(last.value)}L${box.x + box.w + 10} ${ly}`} fill="none" stroke={isPrior ? C.ink3 : l.color} strokeWidth={0.9} opacity={0.7} />
            <g transform={`translate(${ex.toFixed(1)} ${y(last.value).toFixed(1)})`}>
              {isPrior ? <circle r={3} fill="#94A3B8" /> : <Glyph shape={l.shape} r={l.role === 'focus' ? 5.2 : 4.4} fill={l.color} stroke="#0A0F19" sw={1.5} />}
            </g>
            <Txt x={box.x + box.w + 14} y={ly + 1} size={small ? 10.5 : 11.5} weight={l.role === 'focus' ? 700 : 500} fill={isPrior ? C.ink2 : C.ink} narrow={small || textWidth(m.short, 11.5, 600) > right - 20}>
              {m.short}
            </Txt>
            <Txt x={box.x + box.w + 14} y={ly + 12.5} size={10} mono fill={C.ink3}>
              {`${last.value} ${pm(last.ci, 0)}`}
            </Txt>
          </g>
        );
      })}
      <HitLayer label="Arena rating by month" area={box} reach={22} hits={hits} />
    </g>
  );
}

export const arena: PlotDef = {
  id: 'arena',
  tab: 'progress',
  label: 'Arena Elo',
  title: (ctx) => {
    const pts = series(ctx, ctx.focus);
    const first = pts[0];
    const last = pts[pts.length - 1];
    if (pts.length < 2) return `${ctx.focus.short} entered the Arena at ${first.value}, with a wide interval in its first month`;
    return `${ctx.focus.short} entered the Arena at ${first.value} and stands at ${last.value} after ${plural(pts.length - 1, 'month')}`;
  },
  subtitle: () => 'Monthly text ratings. A rating drifts down as stronger models join the pool, so a falling line does not mean that the model got worse.',
  credits: () => ['arena_text'],
  legend: (ctx) => modelLegend(ctx, { prior: true, extra: [{ kind: 'band', label: `95% interval for ${ctx.focus.short}`, color: C.focus }] }),
  height: (w) => (w < 560 ? 360 : clamp(w * 0.46, 410, 480)),
  Body: ArenaBody,
  table: (ctx) => {
    const models = [ctx.focus, ...ctx.rivals.map((r) => r.model)];
    const from = Math.min(...models.map((m) => monthIndex(m.released)));
    return {
      head: ['Month', ...models.map((m) => m.short)],
      rows: steps(from, lastMonth(ctx), 1).map((i) => [monthIso(i), ...models.map((m) => (eloAt(m, i) ? String(eloAt(m, i)!.value) : 'not released'))]),
    };
  },
};

// ---------- saturation ----------

const TRACKED = ['ifeval', 'aime', 'gpqa', 'mmlu_pro', 'swe_verified', 'swe_pro', 'terminal', 'hle', 'frontiermath'];

function bestSoFar(ctx: DossierCtx, benchId: string): { date: string; value: number; m: Model }[] {
  const out: { date: string; value: number; m: Model }[] = [];
  for (const m of [...ctx.listed].sort((a, b) => a.released.localeCompare(b.released))) {
    const s = score(m.slug, benchId);
    if (s.state === 'measured' && (!out.length || s.value > out[out.length - 1].value)) out.push({ date: m.released, value: s.value, m });
  }
  return out;
}

const separation = (ctx: DossierCtx) => TRACKED.map((id) => ({ id, top: topFiveSpread(id, ctx.listed.map((m) => m.slug)) }));

function SaturationBody({ ctx, w, h }: BodyProps) {
  const small = w < 560;
  const right = small ? 116 : 176;
  const box = { x: 34, y: 2, w: w - 34 - right, h: h - 2 - 30 };
  const x = linear([time(START), time(ctx.epoch === 'plus6' ? '2027-06-17' : '2026-12-17')], [box.x, box.x + box.w]);
  const y = linear([0, 100], [box.y + box.h, box.y]);
  const stop = x(time(ctx.asOf));
  const lines = separation(ctx).map(({ id, top }) => ({ id, pts: bestSoFar(ctx, id), open: top?.separated ?? false }));
  const labelY = spread(lines.map((l) => ({ key: l.id, y: y(l.pts[l.pts.length - 1].value) })), small ? 22 : 24, box.y + 10, box.y + box.h - 6);
  const hits: Hit[] = lines.flatMap((l) =>
    l.pts.map((p) => ({
      key: `${l.id}:${p.m.slug}`,
      slug: p.m.slug,
      x: x(time(p.date)),
      y: y(p.value),
      tip: { title: `${bench(l.id).name}: ${p.value.toFixed(1)}%`, sub: `New best by ${p.m.name}`, rows: [{ k: 'Released', v: p.date }, { k: 'Left to gain', v: `${(100 - p.value).toFixed(1)} pts` }], note: l.open ? 'The top five models still differ by more than the interval.' : 'The top five models are too close to tell apart on this benchmark.' },
    })),
  );
  return (
    <g>
      <Watermark {...box} />
      <Axes box={box} x={{ scale: x, ticks: quarterTicks(ctx, small).filter((t) => t <= time(ctx.epoch === 'plus6' ? '2027-06-17' : '2026-12-17')), format: tickLabel }} y={{ scale: y, ticks: steps(0, 100, 20), format: (v) => `${v}`, label: 'Best score so far, %' }} />
      {ctx.epoch === 'plus6' && <AfterLine x={x} box={box} at={TODAY} text="Simulated after 17 Dec 2026" />}
      {ctx.epoch === 'launch' && <AfterLine x={x} box={box} at={ctx.asOf} text={`Launch, ${day(ctx.asOf)}`} />}
      {[...lines].sort((a, b) => Number(a.open) - Number(b.open)).map((l) => {
        const pts = l.pts.map((p) => ({ x: x(time(p.date)), y: y(p.value) }));
        const color = l.open ? C.focus : C.mute;
        const last = pts[pts.length - 1];
        const own = score(ctx.focus.slug, l.id);
        const ly = labelY.get(l.id)!;
        return (
          <g key={l.id}>
            <path d={staircase(pts, stop)} fill="none" stroke={color} strokeWidth={2} strokeLinejoin="round" opacity={l.open ? 1 : 0.85} />
            {pts.map((p, i) => (
              <circle key={i} cx={p.x} cy={p.y} r={2.6} fill={color} stroke="#0A0F19" strokeWidth={1} />
            ))}
            {own.state === 'measured' && <circle cx={x(time(ctx.focus.released))} cy={y(own.value)} r={4.6} fill="#0A0F19" stroke={C.focus} strokeWidth={2} />}
            <path d={`M${stop} ${last.y}L${box.x + box.w + 9} ${ly}`} fill="none" stroke={color} strokeWidth={0.9} opacity={0.7} />
            <Txt x={box.x + box.w + 13} y={ly + 1} size={11} weight={l.open ? 600 : 400} fill={l.open ? C.ink : C.ink2} narrow={small}>
              {bench(l.id).name}
            </Txt>
            <Txt x={box.x + box.w + 13} y={ly + 12} size={9.5} mono fill={C.ink3}>
              {`${l.pts[l.pts.length - 1].value.toFixed(1)}%`}
            </Txt>
          </g>
        );
      })}
      <HitLayer label="Best score so far by benchmark" area={box} reach={18} hits={hits} />
    </g>
  );
}

export const saturation: PlotDef = {
  id: 'saturation',
  tab: 'progress',
  label: 'Benchmark saturation',
  title: (ctx) => {
    const n = separation(ctx).filter((s) => s.top?.separated).length;
    const count = word(n);
    if (n === 0) return 'None of the nine tracked benchmarks still separates the top five models';
    if (n === TRACKED.length) return 'All nine tracked benchmarks still separate the top five models';
    return `${count[0].toUpperCase()}${count.slice(1)} of nine tracked benchmarks still ${n === 1 ? 'separates' : 'separate'} the top five models`;
  },
  subtitle: (ctx) => {
    const open = separation(ctx).filter((s) => s.top?.separated);
    const named = open.length ? ` ${open.length === 1 ? 'The one that still works is' : 'The ones that still work are'} ${list(open.map((o) => bench(o.id).name))}.` : '';
    return `Best verified score by release date. Once the leaders fall inside each other's intervals, a benchmark counts for less in the composite.${named}`;
  },
  credits: () => TRACKED,
  legend: (ctx) => [
    { kind: 'line', label: 'Still separates the top five', color: C.focus },
    { kind: 'line', label: 'Top five too close to tell apart', color: C.mute },
    { kind: 'ring', label: `${ctx.focus.short}, own score`, color: C.focus },
  ],
  height: (w) => (w < 560 ? 400 : clamp(w * 0.47, 420, 490)),
  Body: SaturationBody,
  table: (ctx) => ({
    head: ['Benchmark', 'Best score', 'Held by', 'Fifth best', 'Separates the top five', `${ctx.focus.short}`],
    rows: separation(ctx).map(({ id, top }) => {
      const b = bestSoFar(ctx, id);
      const own = score(ctx.focus.slug, id);
      return [bench(id).name, `${b[b.length - 1].value.toFixed(1)}%`, b[b.length - 1].m.name, top ? `${top.fifth.toFixed(1)}%` : '', top?.separated ? 'yes' : 'no', own.state === 'measured' ? `${own.value.toFixed(1)}%` : 'Unverified'];
    }),
  }),
};
