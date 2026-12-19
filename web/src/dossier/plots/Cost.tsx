import { rivalOf, type DossierCtx } from '../context';
import { categoryPlace } from '../data/copy';
import { bench, CATEGORIES, COMPOSITE_BENCHES } from '../data/benchmarks';
import { costPerCorrect, DEPTHS, LENGTHS, lengthLabel, meanRetention, questionBench, retention, speedRows, type SpeedRow } from '../data/extras';
import { frontier, place } from '../data/rank';
import { blended, categoryIndex, score } from '../data/scores';
import type { Model } from '../data/types';
import { list, ordinal, pm, usd, word } from '../lib/format';
import { inkOn, ramp, SEQUENTIAL } from '../plot/color';
import type { BodyProps, PlotDef } from '../plot/def';
import { textWidth } from '../plot/measure';
import { Axes, AxisLines, Glyph, MissingTag, Txt, Watermark } from '../plot/prims';
import { clamp, linear, log, logTicks, steps } from '../plot/scale';
import { C } from '../plot/theme';
import { HitLayer, type Hit } from '../plot/ui';
import { staircase } from './Pareto';
import { byLayer, look, ModelMark, modelLegend, valueTip } from './shared';

// ---------- category frontiers ----------

const pointsFor = (ctx: DossierCtx, c: (typeof CATEGORIES)[number]) => ctx.listed.map((m) => ({ m, slug: m.slug, x: blended(m), y: categoryIndex(m.slug, c.id).value, ci: categoryIndex(m.slug, c.id).ci }));
const onFrontier = (ctx: DossierCtx) => CATEGORIES.filter((c) => frontier(pointsFor(ctx, c)).some((p) => p.slug === ctx.focus.slug));

function FacetBody({ ctx, w, h }: BodyProps) {
  const cols = w < 640 ? 2 : 3;
  const rows = 6 / cols;
  const gap = w < 640 ? 14 : 22;
  const pw = (w - gap * (cols - 1)) / cols;
  const ph = (h - gap * (rows - 1)) / rows;
  return (
    <g>
      {CATEGORIES.map((c, i) => {
        const ox = (i % cols) * (pw + gap);
        const oy = Math.floor(i / cols) * (ph + gap);
        const box = { x: 24, y: 24, w: pw - 24 - 4, h: ph - 24 - 20 };
        const x = log([0.1, 20], [box.x, box.x + box.w]);
        const y = linear([52, 102], [box.y + box.h, box.y]);
        const all = pointsFor(ctx, c);
        const pts = all.filter((p) => p.y >= 52);
        const front = frontier(all).map((p) => ({ x: x(p.x), y: y(Math.max(52, p.y)) }));
        const p = categoryPlace(ctx, c.id);
        const mine = all.find((q) => q.slug === ctx.focus.slug)!;
        return (
          <g key={c.id} transform={`translate(${ox} ${oy})`}>
            <Txt x={0} y={13} size={12.5} weight={600} fill={C.ink}>
              {c.short}
            </Txt>
            <Txt x={pw - 4} y={13} size={11} mono anchor="end" fill={p.rank <= 3 ? '#8FD6F8' : C.ink3}>
              {`${ordinal(p.rank)} of ${p.of}`}
            </Txt>
            <Watermark {...box} />
            <Axes box={box} size={9.5} x={{ scale: x, ticks: logTicks([0.1, 20], [1]), format: (v) => `$${v}` }} y={{ scale: y, ticks: [60, 80, 100], format: (v) => `${v}` }} />
            <path d={staircase(front, box.x + box.w)} fill="none" stroke={C.good} strokeWidth={7} strokeOpacity={0.1} />
            <path d={staircase(front, box.x + box.w)} fill="none" stroke={C.good} strokeWidth={1.8} strokeLinejoin="round" />
            <g stroke={C.focus} opacity={0.35}>
              <line x1={x(mine.x)} x2={x(mine.x)} y1={y(mine.y) + 10} y2={box.y + box.h} />
            </g>
            {[...pts].sort((a, b) => byLayer(ctx)(a.m, b.m)).map((q) => (
              <ModelMark key={q.slug} ctx={ctx} m={q.m} x={x(q.x)} y={y(q.y)} scale={0.74} showTie={false} />
            ))}
            <HitLayer
              label={`${c.label} against price`}
              area={box}
              reach={18}
              hits={pts.map((q) => ({
                key: q.slug, slug: q.slug, x: x(q.x), y: y(q.y),
                tip: valueTip(ctx, q.m, [{ k: `${c.short} index`, v: `${q.y.toFixed(1)} ${pm(q.ci)}` }, { k: 'Rank', v: `${place(all.map((v) => ({ slug: v.slug, value: v.y, ci: v.ci })), q.slug)!.rank} of ${all.length}` }], { mine: { value: mine.y, ci: mine.ci }, theirs: { value: q.y, ci: q.ci } }),
              }))}
            />
          </g>
        );
      })}
    </g>
  );
}

export const facets: PlotDef = {
  id: 'facets',
  tab: 'cost',
  label: 'Capability per dollar',
  title: (ctx) => {
    const on = onFrontier(ctx);
    return on.length
      ? `${ctx.focus.short} is on the price frontier in ${on.length === 6 ? 'all six categories' : `${word(on.length)} of six categories: ${list(on.map((c) => c.short.toLowerCase()))}`}`
      : `${ctx.focus.short} is off the price frontier in all six categories`;
  },
  subtitle: () => 'One panel per composite category. The vertical axis is the category index, the horizontal axis is the blended price per 1M tokens on a log scale. Being off the line can still mean a tie.',
  credits: () => [...COMPOSITE_BENCHES, 'prices'],
  legend: (ctx) => modelLegend(ctx, { extra: [{ kind: 'line', label: 'Price frontier', color: C.good }] }),
  height: (w) => (w < 640 ? 560 : 452),
  Body: FacetBody,
  table: (ctx) => ({
    head: ['Model', 'Blended $ / 1M', ...CATEGORIES.map((c) => c.short)],
    rows: ctx.standings.map((s) => [s.model.name, usd(s.blended), ...CATEGORIES.map((c) => categoryIndex(s.model.slug, c.id).value.toFixed(1))]),
  }),
};

// ---------- speed ----------

const speedList = (ctx: DossierCtx) => [
  ...speedRows(ctx.focus.slug).map((r) => ({ m: ctx.focus, r })),
  ...ctx.rivals.flatMap((rv) => speedRows(rv.model.slug).slice(0, 1).map((r) => ({ m: rv.model, r }))),
];

function SpeedBody({ ctx, w, h }: BodyProps) {
  const rows = speedList(ctx);
  const small = w < 640;
  const left = small ? 118 : 196;
  const gap = small ? 16 : 40;
  const pw = (w - left - gap) / 2;
  const own = rows.filter((r) => r.m.slug === ctx.focus.slug).length;
  const split = 18;
  const rowH = (h - 34 - 30 - split) / rows.length;
  const top = 26;
  const bottom = h - 32;
  const rowY = (i: number) => top + (i + 0.5) * rowH + (i >= own ? split : 0);
  const maxTps = Math.max(...rows.map((r) => r.r.tps.p90)) * (small ? 1.42 : 1.2);
  const maxTtft = Math.max(...rows.map((r) => r.r.ttft.p95)) * 1.14;
  const a = { x: left, y: top, w: pw, h: bottom - top };
  const b = { x: left + pw + gap, y: top, w: pw, h: bottom - top };
  const xa = linear([0, maxTps], [a.x, a.x + a.w]);
  const xb = linear([0, maxTtft], [b.x, b.x + b.w]);
  const stepFor = (max: number) => [0.5, 1, 2, 5, 10, 20, 50, 100].find((s) => max / s <= 5.5) ?? 100;
  const tip = (m: Model, r: SpeedRow) =>
    valueTip(ctx, m, [
      { k: 'Provider', v: r.provider },
      { k: 'Region', v: r.region },
      { k: 'Tokens per second', v: `${r.tps.p50} (${r.tps.p10} to ${r.tps.p90})` },
      { k: 'First token, median', v: `${r.ttft.p50.toFixed(2)} s` },
      { k: 'First token, p95', v: `${r.ttft.p95.toFixed(2)} s` },
    ]);
  return (
    <g>
      <Watermark {...a} />
      <Watermark {...b} />
      <Txt x={a.x} y={14} size={12} weight={600} fill={C.ink}>
        {small ? 'Tokens per second' : 'Output speed, tokens per second'}
      </Txt>
      <Txt x={b.x} y={14} size={12} weight={600} fill={C.ink}>
        {small ? 'First token, s' : 'Time to first token, seconds'}
      </Txt>
      <Axes box={a} x={{ scale: xa, ticks: steps(0, maxTps, stepFor(maxTps)), format: (v) => `${v}` }} />
      <Axes box={b} x={{ scale: xb, ticks: steps(0, maxTtft, stepFor(maxTtft)), format: (v) => `${v}` }} />
      <line x1={0} x2={w} y1={rowY(own) - rowH / 2 - split / 2} y2={rowY(own) - rowH / 2 - split / 2} stroke="#2C3A51" />
      {rows.map(({ m, r }, i) => {
        const y = rowY(i);
        const l = look(ctx, m);
        const focus = l.role === 'focus';
        const first = focus ? r.provider : m.short;
        return (
          <g key={`${m.slug}${r.provider}${r.region}`}>
            <Txt x={left - 14} y={y - 1} anchor="end" size={small ? 11 : 12} weight={600} fill={C.ink} narrow={small || textWidth(first, 12, 600) > left - 18}>
              {first}
            </Txt>
            <Txt x={left - 14} y={y + 12} anchor="end" size={10} fill={C.ink3} narrow={small}>
              {focus ? r.region : r.provider}
            </Txt>
            <line x1={xa(r.tps.p10)} x2={xa(r.tps.p90)} y1={y} y2={y} stroke={l.color} strokeWidth={5} strokeOpacity={0.28} strokeLinecap="round" />
            <g transform={`translate(${xa(r.tps.p50)} ${y})`}>
              <Glyph shape={l.shape} r={focus ? 6 : 5.2} fill={l.color} stroke="#0A0F19" />
            </g>
            <Txt x={xa(r.tps.p90) + 9} y={y + 4} size={11.5} mono weight={600} fill={C.ink}>
              {r.tps.p50}
            </Txt>
            <line x1={xb(r.ttft.p50)} x2={xb(r.ttft.p95)} y1={y} y2={y} stroke={l.color} strokeWidth={2} strokeOpacity={0.45} />
            <line x1={xb(r.ttft.p95)} x2={xb(r.ttft.p95)} y1={y - 5} y2={y + 5} stroke={l.color} strokeWidth={2} strokeOpacity={0.6} />
            <g transform={`translate(${xb(r.ttft.p50)} ${y})`}>
              <Glyph shape={l.shape} r={focus ? 6 : 5.2} fill={l.color} stroke="#0A0F19" />
            </g>
            <Txt x={xb(r.ttft.p50)} y={y - 11} size={10.5} mono weight={600} anchor="middle" fill={C.ink}>
              {r.ttft.p50.toFixed(2)}
            </Txt>
          </g>
        );
      })}
      <HitLayer
        label="Speed by provider"
        area={{ x: left, y: top, w: w - left, h: bottom - top }}
        hits={rows.map(({ m, r }, i) => ({ key: `${m.slug}${i}`, slug: m.slug, x: left, y: rowY(i) - rowH / 2, w: w - left, h: rowH, tip: tip(m, r) }))}
      />
    </g>
  );
}

export const speed: PlotDef = {
  id: 'speed',
  tab: 'cost',
  label: 'Speed by provider',
  title: (ctx) => {
    const own = [...speedRows(ctx.focus.slug)].sort((a, b) => b.tps.p50 - a.tps.p50);
    const fast = own[0];
    const slow = own[own.length - 1];
    return `${ctx.focus.short} is fastest on ${fast.provider} at ${fast.tps.p50} tokens per second, ${(fast.tps.p50 / slow.tps.p50).toFixed(1)} times its slowest host`;
  },
  subtitle: () => 'The mark is the median. Speed bars run from the 10th to the 90th percentile. First-token lines run from the median to the 95th percentile. Rivals are shown on their own API.',
  credits: () => ['probe'],
  legend: (ctx) => modelLegend(ctx, { field: false }),
  gaps: () => 'No live source exists for this plot yet. ModelSpec speed probes are not running, so treat it as a layout sample.',
  height: (w, ctx) => 64 + 18 + speedList(ctx).length * (w < 640 ? 46 : 50),
  Body: SpeedBody,
  table: (ctx) => ({
    head: ['Model', 'Provider', 'Region', 'Tokens / s, p50', 'p10 to p90', 'First token, p50', 'p95'],
    rows: speedList(ctx).map(({ m, r }) => [m.name, r.provider, r.region, String(r.tps.p50), `${r.tps.p10} to ${r.tps.p90}`, `${r.ttft.p50.toFixed(2)} s`, `${r.ttft.p95.toFixed(2)} s`]),
  }),
};

// ---------- context retention ----------

const RETENTION = [50, 100] as const;
const heat = (v: number) => ramp(SEQUENTIAL, Math.max(0, (v - RETENTION[0]) / (RETENTION[1] - RETENTION[0])) ** 2.1);

function RetentionBody({ ctx, w, h }: BodyProps) {
  const small = w < 640;
  const gridW = small ? w - 46 : Math.min(w * 0.54, 560);
  const box = { x: 46, y: 24, w: gridW - (small ? 0 : 46), h: small ? h * 0.56 : h - 24 - 34 };
  const cw = box.w / LENGTHS.length;
  const ch = box.h / DEPTHS.length;
  const cells = DEPTHS.flatMap((d, r) => LENGTHS.map((len, c) => ({ d, len, r, c, v: retention(ctx.focus.slug, len, d) })));
  const lineBox = small ? { x: 46, y: box.y + box.h + 66, w: w - 46 - 94, h: h - (box.y + box.h + 66) - 30 } : { x: gridW + 62, y: 24, w: w - gridW - 62 - 104, h: h - 24 - 34 };
  const models = [ctx.focus, ...ctx.rivals.map((r) => r.model)];
  const means = models.map((m) => ({ m, pts: LENGTHS.flatMap((len, i) => { const v = meanRetention(m.slug, len); return v === null ? [] : [{ i, v }]; }) }));
  const lowest = Math.min(...means.flatMap((s) => s.pts.map((p) => p.v)));
  const lo = Math.max(0, Math.floor((lowest - 4) / 10) * 10);
  const lx = linear([0, LENGTHS.length - 1], [lineBox.x + 10, lineBox.x + lineBox.w - 6]);
  const ly = linear([lo, 101], [lineBox.y + lineBox.h, lineBox.y]);
  const ends = [...means].sort((a, b) => b.pts[b.pts.length - 1].v - a.pts[a.pts.length - 1].v).map((s) => ({ s, y: ly(s.pts[s.pts.length - 1].v) }));
  for (let pass = 0; pass < 30; pass++)
    for (let i = 1; i < ends.length; i++) {
      const d = 25 - (ends[i].y - ends[i - 1].y);
      if (d > 0) { ends[i].y += d / 2; ends[i - 1].y -= d / 2; }
    }
  const lineHits: Hit[] = means.flatMap(({ m, pts }) => pts.map((p) => ({ key: `${m.slug}:${p.i}`, slug: m.slug, x: lx(p.i), y: ly(p.v), tip: valueTip(ctx, m, [{ k: `Found at ${lengthLabel(LENGTHS[p.i])}`, v: `${p.v.toFixed(1)}%` }]) })));
  return (
    <g>
      <Txt x={box.x} y={12} size={12} weight={600} fill={C.ink}>
        {`${ctx.focus.short}: facts found, % by length and depth`}
      </Txt>
      {cells.map(({ r, c, v }) =>
        v.state === 'measured' ? (
          <rect key={`${r}:${c}`} x={box.x + c * cw + 0.75} y={box.y + r * ch + 0.75} width={cw - 1.5} height={ch - 1.5} fill={heat(v.value)} />
        ) : (
          <rect key={`${r}:${c}`} x={box.x + c * cw + 0.75} y={box.y + r * ch + 0.75} width={cw - 1.5} height={ch - 1.5} fill={C.bad} fillOpacity={0.08} stroke={C.bad} strokeOpacity={0.25} />
        ),
      )}
      <Watermark {...box} over />
      {cells.map(({ r, c, v }) =>
        v.state === 'measured' ? (
          <Txt key={`t${r}:${c}`} x={box.x + (c + 0.5) * cw} y={box.y + (r + 0.5) * ch + 4} size={Math.min(11, ch * 0.46)} mono anchor="middle" fill={inkOn(heat(v.value))}>
            {Math.round(v.value)}
          </Txt>
        ) : null,
      )}
      {DEPTHS.map((d, r) => (r % 2 === 0 ? (
        <Txt key={d} x={box.x - 7} y={box.y + (r + 0.5) * ch + 3.5} size={10} mono anchor="end" fill={C.ink3}>
          {`${d}%`}
        </Txt>
      ) : null))}
      {LENGTHS.map((len, c) => (
        <Txt key={len} x={box.x + (c + 0.5) * cw} y={box.y + box.h + 17} size={10.5} mono anchor="middle" fill={C.ink3}>
          {lengthLabel(len)}
        </Txt>
      ))}
      <AxisLines box={box} />
      <Txt x={box.x + box.w} y={box.y + box.h + 32} size={11} anchor="end" fill={C.ink3}>
        Prompt length in tokens. Rows give the depth of the fact.
      </Txt>
      <HitLayer
        label="Facts found by length and depth"
        area={box}
        hits={cells.map(({ d, len, r, c, v }) => ({
          key: `${r}:${c}`, x: box.x + c * cw, y: box.y + r * ch, w: cw, h: ch,
          tip: v.state === 'measured'
            ? { title: `${lengthLabel(len)} tokens, ${d}% deep`, rows: [{ k: 'Facts found', v: `${v.value.toFixed(1)}% ${pm(v.ci)}`, tone: 'focus' }] }
            : { title: `${lengthLabel(len)} tokens`, rows: [], note: v.state === 'not_applicable' ? v.why : 'Unverified' },
        }))}
      />
      <Txt x={lineBox.x} y={lineBox.y - 12} size={12} weight={600} fill={C.ink}>
        Average over all depths, against rivals
      </Txt>
      <Watermark {...lineBox} />
      <Axes box={lineBox} x={{ scale: lx, ticks: steps(0, LENGTHS.length - 1, 1), format: (i) => lengthLabel(LENGTHS[i]) }} y={{ scale: ly, ticks: steps(lo, 100, lo < 60 ? 20 : 10), format: (v) => `${v}` }} />
      {[...means].reverse().map(({ m, pts }) => {
        const l = look(ctx, m);
        const d = `M${pts.map((p) => `${lx(p.i).toFixed(1)} ${ly(p.v).toFixed(1)}`).join('L')}`;
        return (
          <g key={m.slug}>
            {l.role === 'focus' && <path d={d} fill="none" stroke={C.focus} strokeWidth={8} strokeOpacity={0.14} strokeLinejoin="round" />}
            <path d={d} fill="none" stroke={l.color} strokeWidth={l.role === 'focus' ? 2.6 : 2} strokeLinejoin="round" />
            {pts.map((p) => (
              <g key={p.i} transform={`translate(${lx(p.i).toFixed(1)} ${ly(p.v).toFixed(1)})`}>
                <Glyph shape={l.shape} r={l.role === 'focus' ? 4.6 : 3.8} fill={l.color} stroke="#0A0F19" sw={1.5} />
              </g>
            ))}
          </g>
        );
      })}
      {ends.map(({ s, y }) => {
        const last = s.pts[s.pts.length - 1];
        return (
          <g key={s.m.slug}>
            <Txt x={lineBox.x + lineBox.w + 8} y={y} size={11} weight={s.m.slug === ctx.focus.slug ? 700 : 500} fill={C.ink} narrow>
              {s.m.short}
            </Txt>
            <Txt x={lineBox.x + lineBox.w + 8} y={y + 12} size={10} mono fill={C.ink3}>
              {`${last.v.toFixed(0)}%${LENGTHS[last.i] < 1000 ? ` at ${lengthLabel(LENGTHS[last.i])}` : ''}`}
            </Txt>
          </g>
        );
      })}
      <HitLayer label="Average facts found by length" area={lineBox} reach={20} hits={lineHits} />
    </g>
  );
}

export const context: PlotDef = {
  id: 'context',
  tab: 'cost',
  label: 'Context retention',
  title: (ctx) => {
    const a = meanRetention(ctx.focus.slug, 128);
    const b = meanRetention(ctx.focus.slug, 1000);
    return b === null ? `${ctx.focus.short} finds ${a!.toFixed(0)}% of facts at 128K tokens` : `${ctx.focus.short} finds ${a!.toFixed(0)}% of facts at 128K tokens and ${b.toFixed(0)}% at 1M`;
  },
  subtitle: () => 'A fact is hidden at a set depth in a long prompt and the model must use it in its answer. Facts in the middle are lost most often.',
  credits: () => ['needlebench', 'ruler'],
  legend: (ctx) => [{ kind: 'ramp', label: 'Facts found', stops: [50, 62.5, 75, 87.5, 100].map(heat), ends: ['50%', '100%'] }, ...modelLegend(ctx, { field: false })],
  gaps: (ctx) => {
    const short = ctx.rivals.filter((r) => r.model.window < 900_000);
    return short.length ? `${short.map((r) => `${r.model.short} stops at ${lengthLabel(Math.round(r.model.window / 1000))}, its context window`).join('. ')}.` : null;
  },
  height: (w) => (w < 640 ? 640 : 420),
  Body: RetentionBody,
  table: (ctx) => ({
    head: ['Depth', ...LENGTHS.map(lengthLabel)],
    rows: DEPTHS.map((d) => [`${d}%`, ...LENGTHS.map((len) => { const v = retention(ctx.focus.slug, len, d); return v.state === 'measured' ? `${v.value.toFixed(1)}%` : 'Not applicable'; })]),
  }),
};

// ---------- cost of a correct answer ----------

const costRows = (ctx: DossierCtx) =>
  CATEGORIES.map((c) => ({
    c,
    entries: ctx.listed.flatMap((m) => {
      const v = costPerCorrect(m, c.id);
      return v === null ? [] : [{ m, slug: m.slug, v }];
    }),
  }));

function CorrectBody({ ctx, w, h }: BodyProps) {
  const small = w < 560;
  const left = small ? 88 : 190;
  const right = small ? 58 : 150;
  const box = { x: left, y: 2, w: w - left - right, h: h - 2 - 46 };
  const rows = costRows(ctx);
  const all = rows.flatMap((r) => r.entries.map((e) => e.v));
  const domain: [number, number] = [Math.min(...all) * 0.7, Math.max(...all) * 1.5];
  const x = log(domain, [box.x, box.x + box.w]);
  const rowH = box.h / rows.length;
  const hits: Hit[] = [];
  return (
    <g>
      <Watermark {...box} />
      <Axes box={box} x={{ scale: x, ticks: logTicks(domain, [1]), format: (v) => `$${v}`, label: 'US dollars per correct answer, log scale' }} />
      {rows.map(({ c, entries }, i) => {
        const y = box.y + (i + 0.5) * rowH;
        const mine = entries.find((e) => e.slug === ctx.focus.slug);
        const sorted = [...entries].sort((a, b) => a.v - b.v);
        const rank = sorted.findIndex((e) => e.slug === ctx.focus.slug) + 1;
        for (const e of entries) {
          const acc = score(e.slug, questionBench(c.id));
          hits.push({ key: `${c.id}:${e.slug}`, slug: e.slug, x: x(e.v), y, tip: valueTip(ctx, e.m, [{ k: 'Per correct answer', v: usd(e.v) }, { k: `Right on ${bench(questionBench(c.id)).name}`, v: acc.state === 'measured' ? `${acc.value.toFixed(1)}%` : '' }]) });
        }
        return (
          <g key={c.id}>
            {i > 0 && <line x1={0} x2={w} y1={y - rowH / 2} y2={y - rowH / 2} stroke={C.line} />}
            <Txt x={left - 14} y={y - 1} anchor="end" size={small ? 11.5 : 12.5} weight={600} fill={C.ink}>
              {c.short}
            </Txt>
            <Txt x={left - 14} y={y + 13} anchor="end" size={10} fill={C.ink3} narrow>
              {small ? '' : bench(questionBench(c.id)).name}
            </Txt>
            <line x1={x(sorted[0].v)} x2={x(sorted[sorted.length - 1].v)} y1={y} y2={y} stroke="#2C3A51" />
            {entries.filter((e) => e.slug !== ctx.focus.slug && !rivalOf(ctx, e.slug)).map((e) => (
              <circle key={e.slug} cx={x(e.v)} cy={y} r={3.6} fill={e.m.simulated ? '#0A0F19' : C.mute} stroke={e.m.simulated ? '#94A3B8' : '#0A0F19'} strokeWidth={1.2} />
            ))}
            {ctx.rivals.map((r) => {
              const e = entries.find((v) => v.slug === r.model.slug);
              return e ? (
                <g key={e.slug} transform={`translate(${x(e.v).toFixed(1)} ${y})`}>
                  <Glyph shape={r.shape} r={5} fill={r.color} stroke="#0A0F19" />
                </g>
              ) : null;
            })}
            {mine ? (
              <>
                <circle cx={x(mine.v)} cy={y} r={9.5} fill="none" stroke={C.focus} strokeWidth={1.4} />
                <circle cx={x(mine.v)} cy={y} r={5.6} fill={C.focus} stroke="#0A0F19" strokeWidth={2} />
                <Txt x={w} y={y + 1} anchor="end" size={small ? 12 : 14} mono weight={600} fill={C.ink}>
                  {usd(mine.v)}
                </Txt>
                <Txt x={w} y={y + 14} anchor="end" size={10} mono fill={C.ink3}>
                  {small ? `${rank}/${sorted.length}` : `${ordinal(rank)} lowest of ${sorted.length}`}
                </Txt>
              </>
            ) : (
              <MissingTag x={w} y={y} anchor="end" text="Unverified" />
            )}
          </g>
        );
      })}
      <HitLayer label="Cost per correct answer by category" area={box} reach={16} hits={hits} />
    </g>
  );
}

export const correctCost: PlotDef = {
  id: 'correct',
  tab: 'cost',
  label: 'Cost per correct answer',
  title: (ctx) => {
    const spans = costRows(ctx).flatMap(({ c, entries }) => { const e = entries.find((v) => v.slug === ctx.focus.slug); return e ? [{ c, v: e.v }] : []; }).sort((a, b) => a.v - b.v);
    const hi = spans[spans.length - 1];
    return `A correct ${hi.c.label.toLowerCase()} answer from ${ctx.focus.short} costs ${usd(hi.v)}, against ${usd(spans[0].v)} for ${spans[0].c.label.toLowerCase()}`;
  },
  subtitle: () => 'Tokens used per question, times list price, divided by the share answered right. This is a separate measure. It never feeds the composite or any rank.',
  credits: () => [...CATEGORIES.map((c) => questionBench(c.id)), 'prices'],
  legend: (ctx) => modelLegend(ctx),
  gaps: (ctx) => {
    const open = ctx.listed.filter((m) => CATEGORIES.some((c) => costPerCorrect(m, c.id) === null));
    return open.length ? `${list(open.map((m) => m.short))} ${open.length === 1 ? 'is' : 'are'} missing where the benchmark score is unverified.` : null;
  },
  height: (w) => (w < 560 ? 380 : clamp(w * 0.42, 390, 440)),
  Body: CorrectBody,
  table: (ctx) => ({
    head: ['Model', ...CATEGORIES.map((c) => c.short)],
    rows: ctx.standings.map((s) => [s.model.name, ...CATEGORIES.map((c) => { const v = costPerCorrect(s.model, c.id); return v === null ? 'Unverified' : usd(v); })]),
  }),
};

