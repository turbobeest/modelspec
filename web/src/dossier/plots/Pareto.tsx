import { COMPOSITE_BENCHES } from '../data/benchmarks';
import { frontier } from '../data/rank';
import { day, list, ordinal, pm, rankSpan, usd, word } from '../lib/format';
import type { BodyProps, PlotDef } from '../plot/def';
import { type Box, freest, guideEnd, placeLabels, textWidth, yLabelBox } from '../plot/measure';
import { Axes, Labels, Txt, Watermark } from '../plot/prims';
import { clamp, linear, log, logTicks, steps } from '../plot/scale';
import { C } from '../plot/theme';
import { HitLayer, useHovered, usePlot } from '../plot/ui';
import { byLayer, byRole, labelColor, look, markBox, ModelMark, modelLegend, standingTip } from './shared';

/** Best quality at or below each price, as a staircase: between two models there is nothing to buy. */
export function staircase(points: { x: number; y: number }[], right: number): string {
  if (!points.length) return '';
  const [first, ...rest] = points;
  return `M${first.x} ${first.y}${rest.map((p) => `H${p.x}V${p.y}`).join('')}H${right}`;
}

/** The staircase as thin boxes, so labels keep off the line. */
export const stairBoxes = (points: { x: number; y: number }[], right: number): Box[] =>
  points.flatMap((p, i) => {
    const next = points[i + 1];
    return [
      { x: p.x, y: p.y - 2, w: (next?.x ?? right) - p.x, h: 4 },
      ...(next ? [{ x: next.x - 2, y: next.y, w: 4, h: p.y - next.y }] : []),
    ];
  });

function Body({ ctx, w, h, variant }: BodyProps) {
  const { uid } = usePlot();
  const hover = useHovered();
  const { me } = ctx;
  const near = variant === 'near';
  const box = { x: 36, y: 2, w: w - 36 - 8, h: h - 2 - 46 };
  const base = box.y + box.h;

  const priced = ctx.standings.filter((s) => s.model.hasPrice && s.blended > 0 && s.value > 0);
  const yDomain: [number, number] = near && me.value > 0 ? [me.value - 6.5, Math.min(99, me.value + 6.5)] : [48, 100];
  const shown = priced.filter((s) => s.value >= yDomain[0] && s.value <= yDomain[1]);
  const prices = shown.map((s) => s.blended);
  const xDomain: [number, number] = near && prices.length ? [Math.max(0.01, Math.min(...prices) * 0.72), Math.max(...prices) * 1.45] : [0.1, 20];
  const x = log(xDomain, [box.x, box.x + box.w]);
  const y = linear(yDomain, [base, box.y]);

  const onFrontier = frontier(priced.map((s) => ({ x: s.blended, y: s.value, slug: s.model.slug })));
  const pts = onFrontier.map((p) => ({ x: x(p.x), y: clamp(y(p.y), box.y - 40, base + 40) }));
  const stair = staircase(pts, box.x + box.w);

  const half = Math.SQRT2 * me.ci;
  const bandTop = y(me.value + half * 1.7);
  const bandH = Math.max(0, y(me.value - half * 1.7) - bandTop);
  const focusHasPoint = me.model.hasPrice && me.blended > 0 && me.value > 0;
  const fx = focusHasPoint ? x(me.blended) : box.x;
  const fy = focusHasPoint ? y(me.value) : base;

  const marks: Box[] = [yLabelBox(box, 'ModelSpec Composite'), ...shown.map((s) => markBox(x(s.blended), y(s.value), look(ctx, s.model).r + 2)), ...stairBoxes(pts, box.x + box.w), { x: fx - 1, y: fy, w: 2, h: base - fy }];
  const noteText = ctx.tied.length ? `Tie band: too close to ${ctx.focus.short} to separate` : 'Tie band: no other model falls inside it';
  const noteW = textWidth(noteText, 10.5) + 4;
  const note =
    w > 520
      ? freest(
          [box.x + 10, box.x + box.w - noteW - 10, box.x + box.w * 0.3, box.x + box.w * 0.55].flatMap((left) => [fy - 17, fy + 5].map((top) => ({ x: left, y: top, w: noteW, h: 14, text: true }))),
          [...marks, markBox(fx, fy, 100)],
        )
      : null;

  const order = [...shown].sort((a, b) => byRole(ctx)(b.model, a.model) || b.value - a.value);
  const labels = placeLabels(
    order.map((s) => {
      const l = look(ctx, s.model);
      const strong = l.role === 'focus' || l.role === 'rival';
      return {
        key: s.model.slug,
        text: s.model.short,
        x: x(s.blended),
        y: y(s.value),
        r: l.r + (l.role === 'focus' ? 6 : ctx.tiedSlugs.has(s.model.slug) ? 4.5 : 1),
        size: l.role === 'focus' ? 13 : strong ? 11.5 : 10.5,
        weight: l.role === 'focus' ? 700 : strong ? 600 : 400,
        required: strong || (l.role === 'tied' && w >= 560),
      };
    }),
    note ? [...marks, note] : marks,
    box,
    w < 560,
  );
  const roleOf = new Map(shown.map((s) => [s.model.slug, look(ctx, s.model).role]));
  const hovered = hover && hover !== ctx.focus.slug ? shown.find((s) => s.model.slug === hover) : undefined;

  return (
    <g>
      <defs>
        <clipPath id={`clip-${uid}`}>
          <rect x={box.x} y={box.y} width={box.w} height={box.h} />
        </clipPath>
        <linearGradient id={`band-${uid}`} x1="0" x2="0" y1="0" y2="1">
          <stop offset="0" stopColor={C.focus} stopOpacity={0} />
          <stop offset="0.32" stopColor={C.focus} stopOpacity={0.15} />
          <stop offset="0.68" stopColor={C.focus} stopOpacity={0.15} />
          <stop offset="1" stopColor={C.focus} stopOpacity={0} />
        </linearGradient>
        <linearGradient id={`under-${uid}`} x1="0" x2="0" y1="0" y2="1">
          <stop offset="0" stopColor={C.good} stopOpacity={0.12} />
          <stop offset="1" stopColor={C.good} stopOpacity={0} />
        </linearGradient>
      </defs>
      <Watermark {...box} />
      <Axes
        box={box}
        x={{ scale: x, ticks: logTicks(xDomain, w < 480 ? [1] : [1, 2, 5]), format: (v) => `$${v}`, label: w < 480 ? 'Blended $ per 1M tokens, log' : 'Blended price per 1M tokens, US dollars, log scale', tags: [{ at: fx, text: usd(me.blended), color: C.focus }, ...(hovered ? [{ at: x(hovered.blended), text: usd(hovered.blended), color: C.ink }] : [])] }}
        y={{ scale: y, ticks: near ? steps(Math.ceil(yDomain[0] / 2) * 2, yDomain[1], 2) : steps(50, 100, 10), format: (v) => `${v}`, label: 'ModelSpec Composite', tags: [{ at: fy, text: me.value.toFixed(1), color: C.focus }, ...(hovered ? [{ at: y(hovered.value), text: hovered.value.toFixed(1), color: C.ink }] : [])] }}
      />
      <g clipPath={`url(#clip-${uid})`}>
        {pts.length > 0 && <path d={`${stair}V${base}H${pts[0].x}Z`} fill={`url(#under-${uid})`} />}
        <g className="fade">
          <rect x={box.x} y={bandTop} width={box.w} height={bandH} fill={`url(#band-${uid})`} />
        </g>
        <path d={stair} fill="none" stroke={C.good} strokeWidth={9} strokeOpacity={0.1} strokeLinejoin="round" />
        <path d={stair} fill="none" stroke={C.good} strokeWidth={2} strokeLinejoin="round" />
      </g>
      <g stroke={C.focus} strokeWidth={1} opacity={0.42}>
        <line x1={box.x} x2={guideEnd(labels, ctx.focus.slug, fx - 12, box.x)} y1={fy} y2={fy} />
        <line x1={fx} x2={fx} y1={fy + 12} y2={base} />
      </g>
      {note && (
        <Txt x={note.x + 2} y={note.y + 11} size={10.5} fill="#8FD6F8" halo="#0A0F19">
          {noteText}
        </Txt>
      )}
      {hovered && (
        <g stroke={C.ink} strokeWidth={1} opacity={0.4}>
          <line x1={box.x} x2={guideEnd(labels, hovered.model.slug, x(hovered.blended), box.x)} y1={y(hovered.value)} y2={y(hovered.value)} />
          <line x1={x(hovered.blended)} x2={x(hovered.blended)} y1={y(hovered.value)} y2={base} />
        </g>
      )}
      {shown.map((s) => {
        const l = look(ctx, s.model);
        const strong = l.role === 'focus' || l.role === 'rival';
        return (
          <line
            key={s.model.slug}
            x1={x(s.blended)}
            x2={x(s.blended)}
            y1={clamp(y(s.value + s.ci), box.y, base)}
            y2={clamp(y(s.value - s.ci), box.y, base)}
            stroke={strong ? l.color : C.mute}
            strokeWidth={strong ? 2 : 1.4}
            strokeOpacity={strong ? 0.95 : 0.6}
            strokeLinecap="round"
          />
        );
      })}
      {[...shown]
        .sort((a, b) => byLayer(ctx)(a.model, b.model))
        .map((s) => (
          <ModelMark key={s.model.slug} ctx={ctx} m={s.model} x={x(s.blended)} y={y(s.value)} />
        ))}
      <Labels labels={labels} color={(k) => labelColor(roleOf.get(k) ?? 'listed')} />
      <HitLayer label="Composite against price" area={box} hits={shown.map((s) => ({ key: s.model.slug, slug: s.model.slug, x: x(s.blended), y: y(s.value), tip: standingTip(ctx, s) }))} />
    </g>
  );
}

export const pareto: PlotDef = {
  id: 'pareto',
  tab: 'rank',
  label: 'Pareto frontier',
  title: (ctx) => {
    const { me, tied, focus } = ctx;
    const place = me.rank === 1 ? `has the highest composite of ${me.of} models` : `ranks ${ordinal(me.rank)} of ${me.of}`;
    return tied.length ? `${focus.short} ${place}, tied with ${word(tied.length)} ${tied.length === 1 ? 'other' : 'others'}` : `${focus.short} ${place}, with no ties`;
  },
  subtitle: (ctx) => {
    const others = ctx.tied.map((t) => t.model.short);
    const tie = others.length ? ` The evidence does not separate it from ${list(others, 'or')}.` : '';
    return `Higher and further left is better. The intervals allow ${ctx.me.best === ctx.me.worst ? 'only rank' : 'ranks'} ${rankSpan(ctx.me.best, ctx.me.worst)}.${tie}`;
  },
  credits: () => [...COMPOSITE_BENCHES, 'prices'],
  legend: (ctx) =>
    modelLegend(ctx, {
      tie: true,
      extra: [
        { kind: 'line', label: 'Price frontier', color: C.good },
        { kind: 'band', label: 'Tie band', color: C.focus },
        { kind: 'whisker', label: '95% interval', color: C.mute },
      ],
    }),
  gaps: (ctx) => {
    const partial = ctx.standings.filter((s) => ['qwen4-max', 'mistral-large-4'].includes(s.model.slug));
    return partial.length ? `${list(partial.map((s) => s.model.short))} ${partial.length === 1 ? 'has' : 'have'} 11 of 12 benchmarks verified, so ${partial.length === 1 ? 'its interval is' : 'their intervals are'} wider.` : null;
  },
  height: (w) => (w < 560 ? 380 : clamp(w * 0.5, 430, 520)),
  variants: [
    { id: 'all', label: 'All models' },
    { id: 'near', label: 'Close-up' },
  ],
  Body,
  table: (ctx) => ({
    head: ['Rank', 'Model', 'Composite', '95% interval', 'Rank range', 'Blended $ / 1M', 'Released', 'Against focus'],
    rows: ctx.standings.map((s) => [
      String(s.rank),
      s.model.name,
      s.value.toFixed(1),
      pm(s.ci),
      rankSpan(s.best, s.worst),
      usd(s.blended),
      day(s.model.released),
      s.model.slug === ctx.focus.slug ? 'focus' : ctx.tiedSlugs.has(s.model.slug) ? 'tied' : `${(s.value - ctx.me.value).toFixed(1)}`,
    ]),
  }),
};
