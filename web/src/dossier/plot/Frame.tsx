import { useId, useMemo } from 'react';
import type { DossierCtx } from '../context';
import { bench } from '../data/benchmarks';
import { day } from '../lib/format';
import type { LegendItem, PlotDef } from './def';
import { textWidth, wrap } from './measure';
import { Glyph, LogoMark, Txt, WatermarkDefs } from './prims';
import { C } from './theme';
import { PlotUiContext, type PlotUi, type TipAt } from './ui';

export const dossierUrl = (ctx: DossierCtx) => `modelspec.dev/m/${ctx.focus.id}`;

/** A saved image is not live, so it names its date instead. */
export const epochLabel = (ctx: DossierCtx, live: boolean) =>
  ctx.epoch === 'launch' ? 'At launch' : ctx.epoch === 'plus6' ? '+6 months, simulated' : live ? 'Today, live' : 'As of this date';

// ---------- legend ----------

const LEGEND_SIZE = 11;
const swatchWidth = (i: LegendItem) => (i.kind === 'ramp' ? 74 + (i.ends ? textWidth(i.ends[0], 10, 400, true) + textWidth(i.ends[1], 10, 400, true) + 10 : 0) : i.kind === 'line' || i.kind === 'band' ? 18 : 14);

export function layoutLegend(items: LegendItem[], width: number) {
  let x = 0;
  let row = 0;
  const placed = items.map((item) => {
    const w = swatchWidth(item) + 6 + textWidth(item.label, LEGEND_SIZE) + 16;
    if (x > 0 && x + w - 16 > width) {
      x = 0;
      row++;
    }
    const at = { item, x, row };
    x += w;
    return at;
  });
  return { placed, rows: items.length ? row + 1 : 0 };
}

export function Legend({ x, y, items, width, uid }: { x: number; y: number; items: LegendItem[]; width: number; uid: string }) {
  const { placed } = layoutLegend(items, width);
  return (
    <g>
      {placed.map(({ item, x: dx, row }, i) => {
        const left = x + dx;
        const mid = y + row * 18 + 7;
        const sw = swatchWidth(item);
        return (
          <g key={item.label}>
            <Swatch item={item} x={left} y={mid} id={`lg-${uid}-${i}`} />
            <Txt x={left + sw + 6} y={mid + 3.9} size={LEGEND_SIZE} fill={C.ink2}>
              {item.label}
            </Txt>
          </g>
        );
      })}
    </g>
  );
}

function Swatch({ item, x, y, id }: { item: LegendItem; x: number; y: number; id: string }) {
  const color = item.color ?? C.mute;
  switch (item.kind) {
    case 'focus':
      return (
        <g transform={`translate(${x + 7} ${y})`}>
          <circle r={6.5} fill="none" stroke={C.focus} strokeWidth={1.4} />
          <circle r={3.6} fill={C.focus} />
        </g>
      );
    case 'ring':
      return <circle cx={x + 7} cy={y} r={5.5} fill="none" stroke={color} strokeWidth={1.4} />;
    case 'glyph':
      return (
        <g transform={`translate(${x + 7} ${y})`}>
          <Glyph shape={item.shape ?? 'circle'} r={4.6} fill={item.hollow ? C.plot : color} stroke={item.hollow ? color : C.plot} sw={item.hollow ? 1.3 : 0} dash={item.hollow ? '2 1.6' : undefined} />
        </g>
      );
    case 'line':
      return <line x1={x} x2={x + 18} y1={y} y2={y} stroke={color} strokeWidth={2} strokeDasharray={item.dash ? '4 3' : undefined} />;
    case 'whisker':
      return (
        <g stroke={color} strokeWidth={1.4}>
          <line x1={x + 7} x2={x + 7} y1={y - 6} y2={y + 6} />
          <line x1={x + 4} x2={x + 10} y1={y - 6} y2={y - 6} />
          <line x1={x + 4} x2={x + 10} y1={y + 6} y2={y + 6} />
        </g>
      );
    case 'missing':
      return <rect x={x + 2} y={y - 5} width={10} height={10} rx={2} fill={C.bad} fillOpacity={0.12} stroke={C.bad} strokeOpacity={0.6} />;
    case 'band':
      return (
        <>
          <linearGradient id={id} x1="0" x2="0" y1="0" y2="1">
            <stop offset="0" stopColor={color} stopOpacity={0} />
            <stop offset="0.5" stopColor={color} stopOpacity={0.5} />
            <stop offset="1" stopColor={color} stopOpacity={0} />
          </linearGradient>
          <rect x={x} y={y - 7} width={18} height={14} fill={`url(#${id})`} />
        </>
      );
    case 'ramp': {
      const stops = item.stops ?? [];
      const lw = item.ends ? textWidth(item.ends[0], 10, 400, true) + 5 : 0;
      return (
        <>
          <linearGradient id={id}>
            {stops.map((s, i) => (
              <stop key={s} offset={i / (stops.length - 1)} stopColor={s} />
            ))}
          </linearGradient>
          {item.ends && (
            <Txt x={x} y={y + 3.6} mono size={10} fill={C.ink3}>
              {item.ends[0]}
            </Txt>
          )}
          <rect x={x + lw} y={y - 5} width={74} height={10} rx={2} fill={`url(#${id})`} />
          {item.ends && (
            <Txt x={x + lw + 79} y={y + 3.6} mono size={10} fill={C.ink3}>
              {item.ends[1]}
            </Txt>
          )}
        </>
      );
    }
  }
}

// ---------- credits ----------

export function creditGrid(count: number, width: number, maxCols = 5) {
  const roomy = Math.floor(width / 192);
  const cols = Math.max(1, Math.min(maxCols, count, roomy >= 3 ? roomy : Math.floor(width / 152)));
  const colW = Math.min(width / cols, 320);
  const slim = colW < 192;
  return { cols, colW, slim, rowH: slim ? 49 : 28, rows: Math.ceil(count / cols) };
}

export const creditHeight = (count: number, width: number, maxCols?: number) => {
  const g = creditGrid(count, width, maxCols);
  return 20 + g.rows * g.rowH;
};

/** Every primary source a chart reads, with its version, publisher and verification date. */
export function Credits({ x, y, width, ids, maxCols }: { x: number; y: number; width: number; ids: string[]; maxCols?: number }) {
  const g = creditGrid(ids.length, width, maxCols);
  return (
    <g>
      <line x1={x} x2={x + width} y1={y} y2={y} stroke={C.line} />
      <Txt x={x} y={y + 15} size={10.5} weight={600} fill={C.ink2}>
        Benchmark credits and provenance
      </Txt>
      <Txt x={x + width} y={y + 15} size={10} anchor="end" fill={C.ink3}>
        {width > 420 ? 'Date of last two-key verification' : 'Last verified'}
      </Txt>
      {ids.map((id, i) => {
        const b = bench(id);
        const cx = x + (i % g.cols) * g.colW;
        const cy = y + 31 + Math.floor(i / g.cols) * g.rowH;
        const right = cx + g.colW - 14;
        return (
          <g key={id}>
            {b.verified ? (
              <path d={`M${cx} ${cy - 4}l2.2 2.4 4-4.8`} fill="none" stroke={C.good} strokeWidth={1.5} strokeLinecap="round" strokeLinejoin="round" />
            ) : (
              <rect x={cx} y={cy - 7} width={7} height={7} rx={1.5} fill={C.bad} fillOpacity={0.12} stroke={C.bad} strokeOpacity={0.7} />
            )}
            <Txt x={cx + 11} y={cy} size={10.5} weight={500} fill={C.ink2} narrow={g.colW < 230}>
              {b.name}
            </Txt>
            {g.slim ? (
              <>
                <Txt x={cx + 11} y={cy + 12} size={9.5} fill={C.ink3} narrow>
                  {b.version}
                </Txt>
                <Txt x={cx + 11} y={cy + 23.5} size={9.5} fill={C.ink3} narrow>
                  {b.publisher}
                </Txt>
                <Txt x={cx + 11} y={cy + 34.5} size={9} mono={!!b.verified} fill={b.verified ? C.ink3 : '#FDA4B2'}>
                  {b.verified ?? 'Unverified'}
                </Txt>
              </>
            ) : (
              <>
                <Txt x={right} y={cy} size={b.verified ? 9 : 9.5} mono={!!b.verified} anchor="end" fill={b.verified ? C.ink3 : '#FDA4B2'}>
                  {b.verified ?? 'Unverified'}
                </Txt>
                <Txt x={cx + 11} y={cy + 12} size={9.5} fill={C.ink3} narrow>
                  {`${b.publisher.replace(/\.$/, '')}. ${b.version}`}
                </Txt>
              </>
            )}
          </g>
        );
      })}
    </g>
  );
}

// ---------- footer ----------

export function FrameFooter({ x, y, width, ctx }: { x: number; y: number; width: number; ctx: DossierCtx }) {
  const small = width < 520;
  return (
    <g>
      <line x1={x} x2={x + width} y1={y} y2={y} stroke={C.line} />
      <LogoMark x={x} y={y + 7} size={17} tile />
      <Txt x={x + 23} y={y + 20} size={12.5} weight={600} fill={C.ink}>
        Model
        <tspan fontWeight={400}>Spec</tspan>
      </Txt>
      {!small && (
        <Txt x={x + 98} y={y + 19.6} size={10.5} mono fill={C.ink3}>
          {dossierUrl(ctx)}
        </Txt>
      )}
      <Txt x={x + width} y={y + 19.6} size={10.5} weight={600} anchor="end" fill={C.ink3}>
        {`Verified ${ctx.asOf}`}
      </Txt>
    </g>
  );
}

// ---------- frame ----------

export interface FrameProps {
  def: PlotDef;
  ctx: DossierCtx;
  variant: string;
  width: number;
  /** A fixed height makes the plot fill what is left. Without it the plot sets its own height. */
  height?: number;
  live?: boolean;
  showTip?: (tip: TipAt | null) => void;
  onPick?: (slug: string) => void;
}

export function frameLayout({ def, ctx, variant, width, height }: FrameProps) {
  const pad = width < 560 ? 12 : 20;
  const inner = width - pad * 2;
  const stamp = width >= 620 ? 168 : 0;
  const titleSize = width < 560 ? 15 : 18;
  const title = wrap(def.title(ctx, variant), inner - stamp, titleSize, 600);
  const sub = wrap(def.subtitle(ctx, variant), inner - stamp, 12);
  const legendItems = def.legend(ctx, variant);
  const legend = layoutLegend(legendItems, inner);
  const gapText = def.gaps?.(ctx, variant) ?? null;
  const gaps = gapText ? wrap(gapText, inner - 16, 11) : [];
  const credits = def.credits(ctx, variant);

  const titleY = pad + titleSize * 0.84;
  const subY = titleY + (title.length - 1) * titleSize * 1.2 + 18;
  const legendY = subY + (sub.length - 1) * 15.5 + 13;
  const bodyY = legendY + legend.rows * 18 + (legend.rows ? 10 : 0);
  const tail = 10 + gaps.length * 15 + (gaps.length ? 10 : 4) + creditHeight(credits.length, inner) + 6 + 28 + 6;
  const bodyH = height ? Math.max(120, height - bodyY - tail) : def.height(inner, ctx);
  return {
    pad, inner, titleSize, title, sub, legendItems, gaps, credits, titleY, subY, legendY, bodyY, bodyH,
    gapsY: bodyY + bodyH + 10 + 11,
    creditsY: bodyY + bodyH + 10 + gaps.length * 15 + (gaps.length ? 10 : 4),
    height: height ?? bodyY + bodyH + tail,
  };
}

/** The complete plot: headline, legend, data, credits and source line in one SVG. The page and the exports draw the same one. */
export function PlotFrame(props: FrameProps) {
  const { def, ctx, variant, width, live = false, showTip, onPick } = props;
  const uid = useId().replace(/[^a-zA-Z0-9]/g, '');
  const L = frameLayout(props);
  const ui = useMemo<PlotUi>(() => ({ live, uid, showTip: showTip ?? (() => {}), onPick }), [live, uid, showTip, onPick]);
  const { Body } = def;
  const footerY = L.height - 34;
  return (
    <PlotUiContext.Provider value={ui}>
      <svg xmlns="http://www.w3.org/2000/svg" width={width} height={L.height} viewBox={`0 0 ${width} ${L.height}`} role="group" aria-label={def.title(ctx, variant)} style={{ display: 'block' }}>
        <defs>
          <WatermarkDefs uid={uid} />
        </defs>
        <rect width={width} height={L.height} fill={C.plot} />
        {L.title.map((line, i) => (
          <Txt key={line} x={L.pad} y={L.titleY + i * L.titleSize * 1.2} size={L.titleSize} weight={600} fill={C.ink}>
            {line}
          </Txt>
        ))}
        {L.sub.map((line, i) => (
          <Txt key={line} x={L.pad} y={L.subY + i * 15.5} size={12} fill={C.ink3}>
            {line}
          </Txt>
        ))}
        {width >= 620 && (
          <g>
            <Txt x={width - L.pad} y={L.titleY - 1} anchor="end" size={12} weight={600} fill={ctx.epoch === 'plus6' ? C.human : ctx.epoch === 'today' && live ? C.good : C.ink2}>
              {epochLabel(ctx, live)}
            </Txt>
            <Txt x={width - L.pad} y={L.titleY + 15} anchor="end" size={10.5} mono fill={C.ink3}>
              {`${ctx.asOf}, ${ctx.listed.length} models`}
            </Txt>
          </g>
        )}
        <Legend x={L.pad} y={L.legendY} items={L.legendItems} width={L.inner} uid={uid} />
        <g transform={`translate(${L.pad} ${L.bodyY})`}>
          <Body ctx={ctx} w={L.inner} h={L.bodyH} variant={variant} />
        </g>
        {L.gaps.length > 0 && (
          <g>
            <rect x={L.pad} y={L.gapsY - 8.5} width={9} height={9} rx={2} fill={C.bad} fillOpacity={0.12} stroke={C.bad} strokeOpacity={0.6} />
            {L.gaps.map((line, i) => (
              <Txt key={line} x={L.pad + 15} y={L.gapsY + i * 15} size={11} fill={C.ink2}>
                {line}
              </Txt>
            ))}
          </g>
        )}
        <Credits x={L.pad} y={L.creditsY} width={L.inner} ids={L.credits} />
        <FrameFooter x={L.pad} y={footerY} width={L.inner} ctx={ctx} />
      </svg>
    </PlotUiContext.Provider>
  );
}

export const asOfLine = (ctx: DossierCtx) => `${ctx.listed.length} models listed on ${day(ctx.asOf)}`;
