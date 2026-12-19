import { rivalOf, type DossierCtx } from '../context';
import { AGENTIC_BENCHES, bench } from '../data/benchmarks';
import { costPerAttempt, costPerSuccess } from '../data/extras';
import { frontier, place } from '../data/rank';
import { score } from '../data/scores';
import type { Model } from '../data/types';
import { list, MISSING, ordinal, pm, rankSpan, usd } from '../lib/format';
import type { BodyProps, PlotDef } from '../plot/def';
import { guideEnd, placeLabels, yLabelBox } from '../plot/measure';
import { Axes, AxisLines, Glyph, Labels, MissingTag, Txt, Watermark } from '../plot/prims';
import { clamp, linear, log, logTicks, steps } from '../plot/scale';
import { C } from '../plot/theme';
import { HitLayer, type Hit } from '../plot/ui';
import { benchEntries, Delta } from './CategoryTable';
import { stairBoxes, staircase } from './Pareto';
import { byLayer, byRole, labelColor, look, markBox, ModelMark, modelLegend, valueTip } from './shared';

const TASK: Record<string, string> = {
  swe_verified: 'Fix real GitHub issues',
  terminal: 'Finish jobs in a shell',
  osworld: 'Use a desktop from screenshots',
  webarena: 'Complete tasks on live websites',
  browsecomp: 'Find facts that are hard to find',
};

// ---------- table ----------

const HEAD = 44;

function TableBody({ ctx, w, h }: BodyProps) {
  const { focus } = ctx;
  const fixed = { name: 188, score: 96, rank: 62, attempt: 72, success: 76, rival: 108 };
  const strip = w - fixed.name - fixed.score - fixed.rank - fixed.attempt - fixed.success - fixed.rival * 3;
  const x0 = { strip: fixed.name, score: fixed.name + strip };
  const right = {
    score: x0.score + fixed.score - 8,
    rank: x0.score + fixed.score + fixed.rank - 8,
    attempt: x0.score + fixed.score + fixed.rank + fixed.attempt - 8,
    success: x0.score + fixed.score + fixed.rank + fixed.attempt + fixed.success - 8,
  };
  const rivalRight = (i: number) => right.success + fixed.rival * (i + 1);
  const rowH = (h - HEAD - 4) / AGENTIC_BENCHES.length;
  const hits: Hit[] = [];
  const head = (x: number, a: string, anchor: 'start' | 'end', b?: string) => (
    <g key={`${a}${b}${x}`}>
      {b && (
        <Txt x={x} y={HEAD - 26} size={11} weight={600} anchor={anchor} fill={C.ink2}>
          {a}
        </Txt>
      )}
      <Txt x={x} y={HEAD - 12} size={11} weight={600} anchor={anchor} fill={C.ink2}>
        {b ?? a}
      </Txt>
    </g>
  );
  return (
    <g>
      <Watermark x={0} y={HEAD} w={w} h={h - HEAD - 2} />
      {head(12, 'Benchmark', 'start')}
      {head(x0.strip + 8, 'Where the field sits', 'start')}
      {head(right.score, 'Tasks done', 'end')}
      {head(right.rank, 'Rank', 'end')}
      {head(right.attempt, 'Cost per', 'end', 'attempt')}
      {head(right.success, 'Cost per', 'end', 'success')}
      {ctx.rivals.map((r, i) => (
        <g key={r.model.slug}>
          <g transform={`translate(${rivalRight(i) - 8} ${HEAD - 30})`}>
            <Glyph shape={r.shape} r={4.2} fill={r.color} sw={0} />
          </g>
          <Txt x={rivalRight(i) - 4} y={HEAD - 12} size={11} weight={600} anchor="end" fill={C.ink2} narrow>
            {r.model.short}
          </Txt>
        </g>
      ))}
      {AGENTIC_BENCHES.map((b, i) => {
        const y0 = HEAD + i * rowH;
        const mid = y0 + rowH / 2;
        const entries = benchEntries(ctx, b);
        const mine = score(focus.slug, b);
        const pl = place(entries, focus.slug);
        const field = entries.map((e) => e.value);
        const x = linear([Math.min(...field), Math.max(...field)], [x0.strip + 14, x0.strip + strip - 20]);
        for (const e of entries)
          hits.push({ key: `${b}:${e.slug}`, slug: e.slug, x: x(e.value), y: mid, tip: valueTip(ctx, e.model, [{ k: bench(b).name, v: `${e.value.toFixed(1)}% ${pm(e.ci)}` }, { k: 'Cost per success', v: usd(costPerSuccess(e.model, b)!) }], mine.state === 'measured' ? { mine, theirs: e, unit: ' pts' } : undefined) });
        return (
          <g key={b}>
            {i > 0 && <line x1={0} x2={w} y1={y0} y2={y0} stroke="#2C3A51" />}
            <Txt x={12} y={mid - 2} size={13} weight={600} fill={C.ink}>
              {bench(b).name}
            </Txt>
            <Txt x={12} y={mid + 13} size={10.5} fill={C.ink3}>
              {TASK[b]}
            </Txt>
            <line x1={x0.strip + 8} x2={x0.strip + strip - 14} y1={mid} y2={mid} stroke="#2C3A51" />
            {entries.filter((e) => e.slug !== focus.slug && !rivalOf(ctx, e.slug)).map((e) => (
              <line key={e.slug} x1={x(e.value)} x2={x(e.value)} y1={mid - 7} y2={mid + 7} stroke={C.mute} strokeWidth={1.5} opacity={0.85} />
            ))}
            {ctx.rivals.map((r) => {
              const s = score(r.model.slug, b);
              return s.state === 'measured' ? (
                <g key={r.model.slug} transform={`translate(${x(s.value).toFixed(1)} ${mid})`}>
                  <Glyph shape={r.shape} r={4.6} fill={r.color} stroke="#0A0F19" sw={1.5} />
                </g>
              ) : null;
            })}
            {mine.state === 'measured' ? (
              <>
                <line x1={Math.max(x0.strip + 8, x(mine.value - mine.ci))} x2={Math.min(x0.strip + strip - 6, x(mine.value + mine.ci))} y1={mid} y2={mid} stroke={C.focus} strokeWidth={2.5} strokeLinecap="round" opacity={0.8} />
                <circle cx={x(mine.value)} cy={mid} r={5.8} fill={C.focus} stroke="#0A0F19" strokeWidth={2} />
                <Txt x={right.score - 38} y={mid + 5} size={15} mono weight={600} anchor="end" fill={C.ink}>
                  {mine.value.toFixed(1)}
                </Txt>
                <Txt x={right.score} y={mid + 4} size={10.5} mono anchor="end" fill={C.ink3}>
                  {pm(mine.ci)}
                </Txt>
                <Txt x={right.attempt} y={mid + 4} size={12} mono anchor="end" fill={C.ink2}>
                  {usd(costPerAttempt(focus, b))}
                </Txt>
                <Txt x={right.success} y={mid + 4} size={12.5} mono weight={600} anchor="end" fill={C.ink}>
                  {usd(costPerSuccess(focus, b)!)}
                </Txt>
              </>
            ) : (
              <MissingTag x={right.score} y={mid} anchor="end" text={MISSING[mine.state]} />
            )}
            {pl && (
              <>
                <Txt x={right.rank} y={mid} size={13} mono weight={600} anchor="end" fill={C.ink}>
                  {pl.rank}
                </Txt>
                <Txt x={right.rank} y={mid + 13} size={9.5} mono anchor="end" fill={C.ink3}>
                  {rankSpan(pl.best, pl.worst)}
                </Txt>
              </>
            )}
            {ctx.rivals.map((r, k) => {
              const s = score(r.model.slug, b);
              const px = rivalRight(k) - 4;
              const cost = costPerSuccess(r.model, b);
              return s.state === 'measured' ? (
                <g key={r.model.slug}>
                  <Txt x={px - 42} y={mid} size={12} mono anchor="end" fill={C.ink2}>
                    {s.value.toFixed(1)}
                  </Txt>
                  <Delta x={px} y={mid} mine={mine} theirs={s} />
                  <Txt x={px} y={mid + 14} size={10} mono anchor="end" fill={C.ink3}>
                    {`${usd(cost!)} each`}
                  </Txt>
                </g>
              ) : (
                <MissingTag key={r.model.slug} x={px} y={mid} anchor="end" text={MISSING[s.state]} />
              );
            })}
          </g>
        );
      })}
      <AxisLines box={{ x: 0, y: HEAD, w, h: h - HEAD - 2 }} />
      <HitLayer label="Agentic success by benchmark" area={{ x: x0.strip, y: HEAD, w: strip, h: h - HEAD - 4 }} reach={32} hits={hits} />
    </g>
  );
}

const placesOn = (ctx: DossierCtx) =>
  AGENTIC_BENCHES.flatMap((b) => {
    const p = place(benchEntries(ctx, b), ctx.focus.slug);
    return p ? [{ b, p }] : [];
  }).sort((a, z) => a.p.rank - z.p.rank);

const focusGaps = (ctx: DossierCtx): string | null => {
  const rows = AGENTIC_BENCHES.flatMap((b) => {
    const s = score(ctx.focus.slug, b);
    if (s.state === 'measured') return [];
    return s.state === 'not_applicable'
      ? [`${bench(b).name} does not apply to ${ctx.focus.short}, which reads text only.`]
      : [`${bench(b).name} is unverified for ${ctx.focus.short} because the second key has not confirmed the run.`];
  });
  return rows.length ? rows.join(' ') : null;
};

export const agenticTable: PlotDef = {
  id: 'agentic',
  tab: 'agentic',
  label: 'Agentic success',
  title: (ctx) => {
    const ranked = placesOn(ctx);
    const best = ranked[0];
    const last = ranked[ranked.length - 1];
    if (best.p.rank === last.p.rank) return `${ctx.focus.short} ranks ${ordinal(best.p.rank)} on every verified agent benchmark`;
    return `${ctx.focus.short} ranks ${ordinal(best.p.rank)} on ${bench(best.b).name} and no lower than ${ordinal(last.p.rank)} on any verified agent benchmark`;
  },
  subtitle: (ctx) => `Share of tasks finished, with list-price cost. Cost per success is the cost of one attempt divided by the success rate. Differences read as ${ctx.focus.short} minus the other model.`,
  credits: () => [...AGENTIC_BENCHES, 'prices'],
  legend: (ctx) => modelLegend(ctx),
  gaps: focusGaps,
  height: () => 392,
  minWidth: 960,
  Body: TableBody,
  table: (ctx) => ({
    head: ['Benchmark', 'Model', 'Tasks done', '±CI', 'Cost per attempt', 'Cost per success'],
    rows: AGENTIC_BENCHES.flatMap((b) =>
      [ctx.focus, ...ctx.rivals.map((r) => r.model)].map((m) => {
        const s = score(m.slug, b);
        const c = costPerSuccess(m, b);
        return [bench(b).name, m.name, s.state === 'measured' ? `${s.value.toFixed(1)}%` : MISSING[s.state], s.state === 'measured' ? pm(s.ci) : '', s.state === 'measured' ? usd(costPerAttempt(m, b)) : '', c === null ? '' : usd(c)];
      }),
    ),
  }),
};

// ---------- cost per success ----------

const DEFAULT_BENCH = 'swe_verified';
const pointsOn = (ctx: DossierCtx, b: string) =>
  ctx.listed.flatMap((m) => {
    const s = score(m.slug, b);
    const c = costPerSuccess(m, b);
    return s.state === 'measured' && c !== null ? [{ m, slug: m.slug, x: c, y: s.value, value: s.value, ci: s.ci }] : [];
  });

function ScatterBody({ ctx, w, h, variant }: BodyProps) {
  const b = variant || DEFAULT_BENCH;
  const pts = pointsOn(ctx, b);
  const box = { x: 36, y: 2, w: w - 36 - 8, h: h - 2 - 46 };
  const base = box.y + box.h;
  const xs = pts.map((p) => p.x);
  const xDomain: [number, number] = [Math.min(...xs) * 0.6, Math.max(...xs) * 1.7];
  const lo = Math.max(0, Math.floor((Math.min(...pts.map((p) => p.y)) - 4) / 10) * 10);
  const x = log(xDomain, [box.x, box.x + box.w]);
  const y = linear([lo, 100], [base, box.y]);
  const front = frontier(pts).map((p) => ({ x: x(p.x), y: y(p.y) }));
  const mine = pts.find((p) => p.slug === ctx.focus.slug);
  const yLabel = w < 560 ? '% of tasks finished' : `${bench(b).name}, % of tasks finished`;
  const order = [...pts].sort((a, z) => byRole(ctx)(z.m, a.m) || z.y - a.y);
  const labels = placeLabels(
    order.map((p) => {
      const l = look(ctx, p.m);
      const strong = l.role === 'focus' || l.role === 'rival';
      return { key: p.slug, text: p.m.short, x: x(p.x), y: y(p.y), r: l.r + (l.role === 'focus' ? 6 : 1), size: l.role === 'focus' ? 13 : strong ? 11.5 : 10.5, weight: l.role === 'focus' ? 700 : strong ? 600 : 400, required: strong };
    }),
    [yLabelBox(box, yLabel), ...(mine ? [] : [{ x: box.x + box.w / 2 - 100, y: box.y + 10, w: 200, h: 24, text: true }]), ...pts.map((p) => markBox(x(p.x), y(p.y), look(ctx, p.m).r + 2)), ...stairBoxes(front, box.x + box.w)],
    box,
    w < 560,
  );
  const role = new Map(pts.map((p) => [p.slug, look(ctx, p.m).role]));
  return (
    <g>
      <Watermark {...box} />
      <Axes
        box={box}
        x={{ scale: x, ticks: logTicks(xDomain, w < 560 ? [1] : [1, 2, 5]), format: (v) => `$${v}`, label: 'US dollars per finished task, log scale', tags: mine && [{ at: x(mine.x), text: usd(mine.x), color: C.focus }] }}
        y={{ scale: y, ticks: steps(lo, 100, 20), format: (v) => `${v}`, label: yLabel, tags: mine && [{ at: y(mine.y), text: mine.y.toFixed(1), color: C.focus }] }}
      />
      <path d={staircase(front, box.x + box.w)} fill="none" stroke={C.good} strokeWidth={9} strokeOpacity={0.1} />
      <path d={staircase(front, box.x + box.w)} fill="none" stroke={C.good} strokeWidth={2} strokeLinejoin="round" />
      {mine && (
        <g stroke={C.focus} opacity={0.42}>
          <line x1={box.x} x2={guideEnd(labels, ctx.focus.slug, x(mine.x) - 12, box.x)} y1={y(mine.y)} y2={y(mine.y)} />
          <line x1={x(mine.x)} x2={x(mine.x)} y1={y(mine.y) + 12} y2={base} />
        </g>
      )}
      {pts.map((p) => {
        const l = look(ctx, p.m);
        const strong = l.role === 'focus' || l.role === 'rival';
        return <line key={p.slug} x1={x(p.x)} x2={x(p.x)} y1={y(Math.min(100, p.y + p.ci))} y2={y(Math.max(lo, p.y - p.ci))} stroke={strong ? l.color : C.mute} strokeWidth={strong ? 2 : 1.4} strokeOpacity={strong ? 0.95 : 0.6} strokeLinecap="round" />;
      })}
      {[...pts].sort((a, z) => byLayer(ctx)(a.m, z.m)).map((p) => (
        <ModelMark key={p.slug} ctx={ctx} m={p.m} x={x(p.x)} y={y(p.y)} showTie={false} />
      ))}
      <Labels labels={labels} color={(k) => labelColor(role.get(k) ?? 'listed')} />
      {!mine && <MissingTag x={box.x + box.w / 2} y={box.y + 22} anchor="middle" text={`${ctx.focus.short}: ${MISSING[score(ctx.focus.slug, b).state as 'unverified']}`} />}
      <HitLayer
        label="Tasks finished against cost per success"
        area={box}
        hits={pts.map((p) => ({ key: p.slug, slug: p.slug, x: x(p.x), y: y(p.y), tip: valueTip(ctx, p.m, [{ k: 'Tasks finished', v: `${p.y.toFixed(1)}% ${pm(p.ci)}` }, { k: 'Cost per attempt', v: usd(costPerAttempt(p.m, b)) }, { k: 'Cost per success', v: usd(p.x) }], mine ? { mine, theirs: p, unit: ' pts' } : undefined) }))}
      />
    </g>
  );
}

const absent = (ctx: DossierCtx, b: string): Model[] => ctx.listed.filter((m) => score(m.slug, b).state !== 'measured');

export const successCost: PlotDef = {
  id: 'success',
  tab: 'agentic',
  label: 'Cost per success',
  variants: AGENTIC_BENCHES.map((b) => ({ id: b, label: bench(b).name })),
  title: (ctx, v) => {
    const b = v || DEFAULT_BENCH;
    const c = costPerSuccess(ctx.focus, b);
    if (c === null) return `${ctx.focus.short} has no verified ${bench(b).name} result`;
    const pts = pointsOn(ctx, b);
    const on = frontier(pts).some((p) => p.slug === ctx.focus.slug);
    const cheaper = pts.filter((p) => p.x < c).length;
    return `${ctx.focus.short} finishes ${/^[AEIO]/.test(bench(b).name) ? 'an' : 'a'} ${bench(b).name} task for ${usd(c)}, and ${on ? 'no cheaper model finishes more of them' : `${cheaper} of ${pts.length - 1} models cost less`}`;
  },
  subtitle: () => 'Higher and further left is better. A low price per token can still cost more per finished task when a model uses more tokens or fails more often.',
  credits: (_, v) => [v || DEFAULT_BENCH, 'prices'],
  legend: (ctx) => modelLegend(ctx, { extra: [{ kind: 'line', label: 'Price frontier', color: C.good }, { kind: 'whisker', label: '95% interval', color: C.mute }] }),
  gaps: (ctx, v) => {
    const b = v || DEFAULT_BENCH;
    const out = absent(ctx, b);
    if (!out.length) return null;
    const why = (s: string) => out.filter((m) => score(m.slug, b).state === s).map((m) => m.short);
    const parts = [
      why('unverified').length ? `unverified for ${list(why('unverified'))}` : '',
      why('not_disclosed').length ? `not disclosed for ${list(why('not_disclosed'))}` : '',
      why('not_applicable').length ? `not applicable to ${list(why('not_applicable'))}, which read text only` : '',
    ].filter(Boolean);
    const last = parts.pop();
    return `Not plotted: ${bench(b).name} is ${parts.length ? `${parts.join(', ')}, and ` : ''}${last}.`;
  },
  height: (w) => (w < 560 ? 360 : clamp(w * 0.46, 410, 480)),
  Body: ScatterBody,
  table: (ctx, v) => {
    const b = v || DEFAULT_BENCH;
    return {
      head: ['Model', `${bench(b).name}`, 'Cost per attempt', 'Cost per success'],
      rows: ctx.standings.map(({ model: m }) => {
        const s = score(m.slug, b);
        const c = costPerSuccess(m, b);
        return [m.name, s.state === 'measured' ? `${s.value.toFixed(1)}%` : MISSING[s.state], c === null ? '' : usd(costPerAttempt(m, b)), c === null ? '' : usd(c)];
      }),
    };
  },
};
