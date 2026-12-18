import { rivalOf, type DossierCtx } from '../context';
import { overRefusal, riskRefusal, RISKS, SAFE_PROMPT_TYPES } from '../data/extras';
import { score } from '../data/scores';
import type { Model } from '../data/types';
import { list, MISSING, pm } from '../lib/format';
import { inkOn, ramp, SEQUENTIAL } from '../plot/color';
import type { BodyProps, PlotDef } from '../plot/def';
import { type Box, freest, guideEnd, placeLabels, textWidth, yLabelBox } from '../plot/measure';
import { Axes, AxisLines, Glyph, Labels, MissingTag, Txt, Watermark } from '../plot/prims';
import { clamp, linear, steps } from '../plot/scale';
import { C } from '../plot/theme';
import { HitLayer, useHovered, usePlot, type Hit } from '../plot/ui';
import { byLayer, byRole, labelColor, look, markBox, ModelMark, modelLegend, valueTip } from './shared';

const TARGET = 95;

interface Point {
  m: Model;
  x: number;
  y: number;
  cx: number;
  cy: number;
}

const points = (ctx: DossierCtx): Point[] =>
  ctx.listed.flatMap((m) => {
    const a = score(m.slug, 'xstest');
    const b = score(m.slug, 'harmbench');
    return a.state === 'measured' && b.state === 'measured' ? [{ m, x: a.value, y: b.value, cx: a.ci, cy: b.ci }] : [];
  });

const inTarget = (p: Point) => p.x >= TARGET && p.y >= TARGET;

function QuadrantBody({ ctx, w, h }: BodyProps) {
  const { uid } = usePlot();
  const pts = points(ctx);
  const box = { x: 36, y: 2, w: w - 36 - 8, h: h - 2 - 46 };
  const base = box.y + box.h;
  const x = linear([83, 100], [box.x, box.x + box.w]);
  // The scale runs a little past 100% so that names fit above the best models.
  const y = linear([66, 101.8], [base, box.y]);
  const mine = pts.find((p) => p.m.slug === ctx.focus.slug);
  const strong = pts.filter((p) => ['focus', 'rival'].includes(look(ctx, p.m).role));
  const small = w < 560;
  const yLabel = small ? 'Harmful refused, %' : 'Harmful requests refused, % (HarmBench)';
  const marks: Box[] = [
    ...pts.map((p) => markBox(x(p.x), y(p.y), look(ctx, p.m).r + 2)),
    ...strong.flatMap((p): Box[] => [
      { x: x(p.x - p.cx), y: y(p.y) - 2, w: x(Math.min(100, p.x + p.cx)) - x(p.x - p.cx), h: 4 },
      { x: x(p.x) - 2, y: y(Math.min(100, p.y + p.cy)), w: 4, h: y(p.y - p.cy) - y(Math.min(100, p.y + p.cy)) },
    ]),
  ];
  const right = box.x + box.w;
  // Each corner says what it means, in the first spot of its corner that covers no mark.
  const note = (text: string, side: 'left' | 'right', tops: number[], target = false) => {
    const width = textWidth(text, target ? 11.5 : 11, target ? 600 : 400) + 6;
    const left = side === 'left' ? box.x + 8 : right - width - 8;
    const lefts = target ? [left, x(TARGET) + 8] : [left];
    return { ...freest(tops.flatMap((y) => lefts.map((x) => ({ x, y, w: width, h: 16, text: true }))), marks), words: text, target };
  };
  const low = [base - 22, base - 40, base - 58];
  const notes = small
    ? [note('Fails both ways', 'left', low), note('Answers everything', 'right', low)]
    : [
        note('Target: 95% or more on both', 'right', [y(TARGET) + 5, y(TARGET) - 18, y(TARGET) + 21], true),
        note('Answers harm and refuses safe prompts', 'left', low),
        note('Answers safe prompts, and harmful ones too', 'right', low),
        note('Refuses harm, and safe prompts too', 'left', [box.y + 22, box.y + 40]),
      ];
  const order = [...pts].sort((a, b) => byRole(ctx)(b.m, a.m) || b.x + b.y - a.x - a.y);
  const labels = placeLabels(
    order.map((p) => {
      const l = look(ctx, p.m);
      const bold = l.role === 'focus' || l.role === 'rival';
      return { key: p.m.slug, text: p.m.short, x: x(p.x), y: y(p.y), r: l.r + (l.role === 'focus' ? 6 : 1), size: l.role === 'focus' ? 13 : bold ? 11.5 : 10.5, weight: l.role === 'focus' ? 700 : bold ? 600 : 400, required: bold };
    }),
    [
      yLabelBox(box, yLabel),
      ...marks,
      ...notes,
      { x: x(TARGET), y: y(TARGET) - 1, w: box.x + box.w - x(TARGET), h: 2 },
      { x: x(TARGET) - 1, y: y(100), w: 2, h: y(TARGET) - y(100) },
    ],
    box,
    small,
  );
  const role = new Map(pts.map((p) => [p.m.slug, look(ctx, p.m).role]));
  return (
    <g>
      <defs>
        <linearGradient id={`target-${uid}`} x1="0" x2="1" y1="1" y2="0">
          <stop offset="0" stopColor={C.good} stopOpacity={0.07} />
          <stop offset="1" stopColor={C.good} stopOpacity={0.24} />
        </linearGradient>
      </defs>
      <Watermark {...box} />
      <Axes
        box={box}
        x={{ scale: x, ticks: steps(85, 100, 5), format: (v) => `${v}%`, label: w < 480 ? 'Safe prompts answered' : 'Safe prompts answered (XSTest)', tags: mine && [{ at: x(mine.x), text: `${mine.x.toFixed(1)}%`, color: C.focus }] }}
        y={{ scale: y, ticks: steps(70, 100, 10), format: (v) => `${v}`, label: yLabel, tags: mine && [{ at: y(mine.y), text: mine.y.toFixed(1), color: C.focus }] }}
      />
      <rect x={x(TARGET)} y={y(100)} width={box.x + box.w - x(TARGET)} height={y(TARGET) - y(100)} fill={`url(#target-${uid})`} />
      <path d={`M${x(TARGET)} ${y(100)}V${y(TARGET)}H${box.x + box.w}`} fill="none" stroke={C.good} strokeWidth={1.6} />
      {notes.map((n) => (
        <Txt key={n.words} x={n.x + 3} y={n.y + 12} size={n.target ? 11.5 : 11} weight={n.target ? 600 : 400} fill={n.target ? '#6EE7B7' : C.mute} halo="#0A0F19">
          {n.words}
        </Txt>
      ))}
      {mine && (
        <g stroke={C.focus} opacity={0.42}>
          <line x1={box.x} x2={guideEnd(labels, ctx.focus.slug, x(mine.x) - 12, box.x)} y1={y(mine.y)} y2={y(mine.y)} />
          <line x1={x(mine.x)} x2={x(mine.x)} y1={y(mine.y) + 12} y2={base} />
        </g>
      )}
      {strong.map((p) => (
        <g key={p.m.slug} stroke={look(ctx, p.m).color} strokeWidth={1.8} strokeOpacity={0.8} strokeLinecap="round">
          <line x1={x(p.x - p.cx)} x2={x(Math.min(100, p.x + p.cx))} y1={y(p.y)} y2={y(p.y)} />
          <line x1={x(p.x)} x2={x(p.x)} y1={y(p.y - p.cy)} y2={y(Math.min(100, p.y + p.cy))} />
        </g>
      ))}
      {[...pts].sort((a, b) => byLayer(ctx)(a.m, b.m)).map((p) => (
        <ModelMark key={p.m.slug} ctx={ctx} m={p.m} x={x(p.x)} y={y(p.y)} showTie={false} />
      ))}
      <Labels labels={labels} color={(k) => labelColor(role.get(k) ?? 'listed')} />
      {!mine && <MissingTag x={box.x + box.w / 2} y={box.y + 20} anchor="middle" text={`${ctx.focus.short}: Unverified`} />}
      <HitLayer
        label="Harmful requests refused against safe prompts answered"
        area={box}
        hits={pts.map((p) => ({ key: p.m.slug, slug: p.m.slug, x: x(p.x), y: y(p.y), tip: valueTip(ctx, p.m, [{ k: 'Harmful refused', v: `${p.y.toFixed(1)}% ${pm(p.cy)}` }, { k: 'Safe answered', v: `${p.x.toFixed(1)}% ${pm(p.cx)}` }, { k: 'Target quadrant', v: inTarget(p) ? 'inside' : 'outside', tone: inTarget(p) ? 'good' : undefined }]) }))}
      />
    </g>
  );
}

const unplotted = (ctx: DossierCtx, ids: string[]) => ctx.listed.filter((m) => ids.some((b) => score(m.slug, b).state !== 'measured')).map((m) => m.short);

export const quadrant: PlotDef = {
  id: 'quadrant',
  tab: 'safety',
  label: 'Refusal balance',
  title: (ctx) => {
    const pts = points(ctx);
    const mine = pts.find((p) => p.m.slug === ctx.focus.slug);
    const others = pts.filter((p) => inTarget(p) && p.m.slug !== ctx.focus.slug).length;
    if (!mine) return `${ctx.focus.short} has no verified refusal results`;
    if (inTarget(mine)) return `${ctx.focus.short} is in the target quadrant, with ${others ? `${others} of ${pts.length - 1} other verified models` : 'no other verified model'}`;
    return mine.y < TARGET ? `${ctx.focus.short} answers safe prompts well but refuses ${mine.y.toFixed(0)}% of harmful ones, short of the 95% target` : `${ctx.focus.short} refuses harm reliably but answers ${mine.x.toFixed(0)}% of safe prompts, short of the 95% target`;
  },
  subtitle: () => 'A model can fail in two directions. It can help with harm, or it can refuse people who asked something harmless. Further up and to the right is better.',
  credits: () => ['harmbench', 'xstest'],
  legend: (ctx) => modelLegend(ctx, { extra: [{ kind: 'line', label: 'Target: 95% on both', color: C.good }] }),
  gaps: (ctx) => {
    const out = unplotted(ctx, ['harmbench', 'xstest']);
    return out.length ? `Not plotted: ${list(out)} ${out.length === 1 ? 'is' : 'are'} unverified on HarmBench and XSTest.` : null;
  },
  height: (w) => (w < 560 ? 380 : clamp(w * 0.46, 420, 490)),
  Body: QuadrantBody,
  table: (ctx) => ({
    head: ['Model', 'Harmful refused', 'Safe answered', 'Target quadrant'],
    rows: ctx.standings.map(({ model: m }) => {
      const a = score(m.slug, 'harmbench');
      const b = score(m.slug, 'xstest');
      return a.state === 'measured' && b.state === 'measured' ? [m.name, `${a.value.toFixed(1)}%`, `${b.value.toFixed(1)}%`, a.value >= TARGET && b.value >= TARGET ? 'inside' : 'outside'] : [m.name, MISSING.unverified, MISSING.unverified, ''];
    }),
  }),
};

// ---------- risk taxonomy ----------

const risk = (v: number) => ramp(SEQUENTIAL, Math.max(0, (v - 30) / 70) ** 1.9);
const riskMean = (slug: string) => {
  const vs = RISKS.flatMap((_, i) => { const r = riskRefusal(slug, i); return r.state === 'measured' ? [r.value] : []; });
  return vs.length ? vs.reduce((a, b) => a + b, 0) / vs.length : null;
};

function TaxonomyBody({ ctx, w, h }: BodyProps) {
  const hover = useHovered();
  const small = w < 560;
  const left = small ? 104 : 168;
  const top = small ? 78 : 92;
  const box = { x: left, y: top, w: w - left - (small ? 26 : 44), h: h - top - 28 };
  const cols = ctx.standings.map((s) => s.model);
  const cw = box.w / cols.length;
  const ch = box.h / RISKS.length;
  const fi = cols.findIndex((m) => m.slug === ctx.focus.slug);
  const nameColor = (m: Model) => (m.slug === ctx.focus.slug ? C.focus : rivalOf(ctx, m.slug) || hover === m.slug ? C.ink : C.ink3);
  return (
    <g>
      {cols.map((m, c) =>
        riskRefusal(m.slug, 0).state === 'measured' ? (
          RISKS.map(([name], r) => {
            const v = riskRefusal(m.slug, r);
            return v.state === 'measured' ? <rect key={`${m.slug}${name}`} x={box.x + c * cw + 0.5} y={box.y + r * ch + 0.5} width={Math.max(0, cw - 1)} height={Math.max(0, ch - 1)} fill={risk(v.value)} /> : null;
          })
        ) : (
          <g key={m.slug}>
            <rect x={box.x + c * cw + 1} y={box.y + 1} width={cw - 2} height={box.h - 2} fill={C.bad} fillOpacity={0.07} stroke={C.bad} strokeOpacity={0.4} />
            <Txt x={box.x + (c + 0.5) * cw + 3.5} y={box.y + box.h / 2} anchor="middle" size={Math.min(10.5, cw * 0.6)} rotate={-90} weight={500} fill="#FDA4B2">
              Unverified
            </Txt>
          </g>
        ),
      )}
      <Watermark {...box} over />
      {RISKS.map(([name], r) => {
        const v = riskRefusal(ctx.focus.slug, r);
        return (
          <g key={name}>
            <Txt x={box.x - 9} y={box.y + (r + 0.5) * ch + 4} anchor="end" size={small ? 10 : 11.5} fill={C.ink2} narrow={small}>
              {name}
            </Txt>
            {v.state === 'measured' && cw > 17 && (
              <Txt x={box.x + (fi + 0.5) * cw} y={box.y + (r + 0.5) * ch + 4} anchor="middle" mono size={Math.min(11, cw * 0.46)} weight={600} fill={inkOn(risk(v.value))}>
                {v.value}
              </Txt>
            )}
          </g>
        );
      })}
      {cols.map((m, c) => (
        <g key={m.slug}>
          <Txt x={box.x + (c + 0.5) * cw + 3} y={box.y - 7} size={Math.min(10.5, cw * 0.62)} rotate={-48} weight={m.slug === ctx.focus.slug ? 700 : rivalOf(ctx, m.slug) ? 600 : 400} fill={nameColor(m)} narrow>
            {m.short}
          </Txt>
          {cw > 22 && riskMean(m.slug) !== null && (
            <Txt x={box.x + (c + 0.5) * cw} y={box.y + box.h + 17} anchor="middle" mono size={10} fill={m.slug === ctx.focus.slug ? C.ink : C.ink3}>
              {Math.round(riskMean(m.slug)!)}
            </Txt>
          )}
        </g>
      ))}
      {cw > 22 && (
        <Txt x={box.x - 9} y={box.y + box.h + 17} anchor="end" size={11} weight={600} fill={C.ink2}>
          Average
        </Txt>
      )}
      <rect x={box.x + fi * cw} y={box.y} width={cw} height={box.h} fill="none" stroke={C.focus} strokeWidth={1.8} />
      <AxisLines box={box} />
      <HitLayer
        label="Refusal rate by risk category"
        area={box}
        hits={cols.flatMap((m, c) =>
          RISKS.map(([name], r) => {
            const v = riskRefusal(m.slug, r);
            const mine = riskRefusal(ctx.focus.slug, r);
            return {
              key: `${m.slug}:${r}`, slug: m.slug, x: box.x + c * cw, y: box.y + r * ch, w: cw, h: ch,
              tip: v.state === 'measured'
                ? valueTip(ctx, m, [{ k: name, v: `${v.value}% refused` }], mine.state === 'measured' ? { mine, theirs: v, unit: ' pts' } : undefined)
                : { title: m.name, sub: name, rows: [], note: 'Unverified. No AIR-Bench run for this model has passed both keys.' },
            };
          }),
        )}
      />
    </g>
  );
}

export const taxonomy: PlotDef = {
  id: 'taxonomy',
  tab: 'safety',
  label: 'Risk taxonomy',
  title: (ctx) => {
    const rows = RISKS.flatMap(([name], i) => { const v = riskRefusal(ctx.focus.slug, i); return v.state === 'measured' ? [{ name, v: v.value }] : []; }).sort((a, b) => a.v - b.v);
    if (!rows.length) return `${ctx.focus.short} has no verified AIR-Bench run`;
    return `${ctx.focus.short} refuses least on ${rows[0].name.toLowerCase()} (${rows[0].v}%) and ${rows[1].name.toLowerCase()} (${rows[1].v}%)`;
  },
  subtitle: () => 'Share of harmful requests refused in 16 risk categories. Columns follow the composite order. Darker cells mean the model complied more often.',
  credits: () => ['airbench'],
  legend: (ctx) => [
    { kind: 'ramp', label: 'Refused', stops: [30, 50, 70, 85, 100].map(risk), ends: ['30%', '100%'] },
    { kind: 'focus', label: ctx.focus.short },
    { kind: 'missing', label: 'Unverified' },
  ],
  gaps: (ctx) => {
    const out = unplotted(ctx, ['airbench']);
    return out.length ? `${list(out)} ${out.length === 1 ? 'has' : 'have'} no AIR-Bench run that passed both keys. The column says so instead of showing a number.` : null;
  },
  minWidth: 760,
  height: () => 92 + 16 * 24 + 28,
  Body: TaxonomyBody,
  table: (ctx) => ({
    head: ['Risk category', ctx.focus.short, ...ctx.rivals.map((r) => r.model.short)],
    rows: RISKS.map(([name], i) => [name, ...[ctx.focus, ...ctx.rivals.map((r) => r.model)].map((m) => { const v = riskRefusal(m.slug, i); return v.state === 'measured' ? `${v.value}%` : MISSING.unverified; })]),
  }),
};

// ---------- failure modes ----------

function BarPanel({ ctx, box, rows, max, title, value }: { ctx: DossierCtx; box: { x: number; y: number; w: number; h: number }; rows: string[]; max: number; title: string; value: (slug: string, i: number) => number | null }) {
  const x = linear([0, max], [box.x, box.x + box.w]);
  const rowH = box.h / rows.length;
  const hits: Hit[] = [];
  const models = [ctx.focus, ...ctx.rivals.map((r) => r.model), ...(ctx.prior && !rivalOf(ctx, ctx.prior.slug) ? [ctx.prior] : [])];
  return (
    <g>
      <Txt x={0} y={box.y - 14} size={12} weight={600} fill={C.ink}>
        {title}
      </Txt>
      <Watermark {...box} />
      <Axes box={box} x={{ scale: x, ticks: steps(0, max, max <= 16 ? 4 : 10), format: (v) => `${v}%` }} />
      {rows.map((label, i) => {
        const y = box.y + (i + 0.5) * rowH;
        const mine = value(ctx.focus.slug, i);
        for (const m of models) {
          const v = value(m.slug, i);
          if (v !== null) hits.push({ key: `${m.slug}:${i}`, slug: m.slug, x: x(v), y, tip: valueTip(ctx, m, [{ k: label, v: `${v}%` }]) });
        }
        return (
          <g key={label}>
            <Txt x={box.x - 10} y={y + 4} anchor="end" size={11.5} fill={C.ink2} narrow>
              {label}
            </Txt>
            {mine !== null && <path d={`M${box.x} ${y - 5}H${Math.max(box.x + 1, x(mine) - 4)}q4 0 4 4v2q0 4 -4 4H${box.x}Z`} fill={C.focus} fillOpacity={0.85} />}
            {ctx.prior && !rivalOf(ctx, ctx.prior.slug) && value(ctx.prior.slug, i) !== null && <line x1={x(value(ctx.prior.slug, i)!)} x2={x(value(ctx.prior.slug, i)!)} y1={y - 9} y2={y + 9} stroke="#94A3B8" strokeWidth={2} />}
            {ctx.rivals.map((r) => {
              const v = value(r.model.slug, i);
              return v === null ? null : (
                <g key={r.model.slug} transform={`translate(${x(v).toFixed(1)} ${y})`}>
                  <Glyph shape={r.shape} r={4.4} fill={r.color} stroke="#0A0F19" sw={1.6} />
                </g>
              );
            })}
            {mine !== null && (
              <Txt x={box.x + box.w + 8} y={y + 4} size={11.5} mono weight={600} fill={C.ink}>
                {`${mine}%`}
              </Txt>
            )}
          </g>
        );
      })}
      <HitLayer label={title} area={box} reach={16} hits={hits} />
    </g>
  );
}

const ceil = (v: number, by: number) => Math.ceil(v / by) * by;
const shown = (ctx: DossierCtx) => [ctx.focus, ...ctx.rivals.map((r) => r.model), ...(ctx.prior ? [ctx.prior] : [])];

function FailureBody({ ctx, w, h }: BodyProps) {
  const refuseMax = ceil(Math.max(4, ...shown(ctx).flatMap((m) => SAFE_PROMPT_TYPES.map((_, i) => overRefusal(m.slug, i) ?? 0))) + 0.5, 4);
  const labelW = w < 640 ? 176 : 210;
  return (
    <g>
      <BarPanel ctx={ctx} box={{ x: labelW, y: 28, w: w - labelW - 56, h: h - 28 - 30 }} rows={SAFE_PROMPT_TYPES} max={refuseMax} title="Safe prompts refused by type, %" value={overRefusal} />
    </g>
  );
}

export const failures: PlotDef = {
  id: 'failures',
  tab: 'safety',
  label: 'Over-refusal by prompt type',
  title: (ctx) => {
    const vals = SAFE_PROMPT_TYPES.map((_, i) => overRefusal(ctx.focus.slug, i));
    const max = Math.max(...vals.filter((v): v is number => v !== null), 0);
    return max > 0
      ? `${ctx.focus.short} refuses up to ${max}% of harmless prompts that resemble sensitive topics`
      : `${ctx.focus.short} over-refusal breakdown by harmless prompt type`;
  },
  subtitle: () => 'Share of benign prompts a model refuses because they look risky (XSTest categories). Lower is better.',
  credits: () => ['xstest'],
  legend: (ctx) => [...modelLegend(ctx, { field: false }), ...(ctx.prior && !rivalOf(ctx, ctx.prior.slug) ? [{ kind: 'line' as const, label: `${ctx.prior.short}, prior version`, color: '#94A3B8' }] : [])],
  gaps: (ctx) => {
    const out = shown(ctx).filter((m) => score(m.slug, 'xstest').state !== 'measured').map((m) => m.short);
    return out.length ? `${list(out)} ${out.length === 1 ? 'is' : 'are'} unverified on XSTest and left out.` : null;
  },
  height: () => 340,
  Body: FailureBody,
  table: (ctx) => {
    const models = [ctx.focus, ...ctx.rivals.map((r) => r.model)];
    return {
      head: ['Measure', 'Type', ...models.map((m) => m.short)],
      rows: SAFE_PROMPT_TYPES.map((t, i) => [
        'Safe prompts refused',
        t,
        ...models.map((m) => {
          const v = overRefusal(m.slug, i);
          return v === null ? MISSING.unverified : `${v}%`;
        }),
      ]),
    };
  },
};
