import type { ReactNode } from 'react';
import type { Shape } from '../context';
import type { Box, PlacedLabel } from './measure';
import type { Scale } from './scale';
import { C, MONO, SANS } from './theme';
import { usePlot } from './ui';

interface TxtProps {
  x: number;
  y: number;
  children: ReactNode;
  size?: number;
  fill?: string;
  weight?: number;
  anchor?: 'start' | 'middle' | 'end';
  mono?: boolean;
  narrow?: boolean;
  opacity?: number;
  rotate?: number;
  halo?: string;
}

export function Txt({ x, y, children, size = 11, fill = C.ink2, weight = 400, anchor = 'start', mono, narrow, opacity, rotate, halo }: TxtProps) {
  return (
    <text
      x={x}
      y={y}
      fontFamily={mono ? MONO : SANS}
      fontSize={size}
      fontWeight={weight}
      fontStretch={narrow ? '86%' : undefined}
      textAnchor={anchor === 'start' ? undefined : anchor}
      fill={fill}
      opacity={opacity}
      transform={rotate ? `rotate(${rotate} ${x} ${y})` : undefined}
      stroke={halo}
      strokeWidth={halo ? 3 : undefined}
      strokeLinejoin={halo ? 'round' : undefined}
      paintOrder={halo ? 'stroke' : undefined}
    >
      {children}
    </text>
  );
}

const SHAPES: Record<Shape, (r: number) => string> = {
  circle: (r) => `M${-r} 0a${r} ${r} 0 1 0 ${2 * r} 0a${r} ${r} 0 1 0 ${-2 * r} 0Z`,
  square: (r) => {
    const s = r * 0.9;
    return `M${-s} ${-s}H${s}V${s}H${-s}Z`;
  },
  triangle: (r) => `M0 ${-r * 1.18}L${r * 1.08} ${r * 0.8}H${-r * 1.08}Z`,
  diamond: (r) => `M0 ${-r * 1.2}L${r * 1.2} 0L0 ${r * 1.2}L${-r * 1.2} 0Z`,
};

export const shapePath = (shape: Shape, r: number) => SHAPES[shape](r);

export function Glyph({ shape, r, fill, stroke = C.plot, sw = 2, dash }: { shape: Shape; r: number; fill: string; stroke?: string; sw?: number; dash?: string }) {
  return <path d={SHAPES[shape](r)} fill={fill} stroke={stroke} strokeWidth={sw} strokeDasharray={dash} strokeLinejoin="round" paintOrder="stroke" />;
}

/** The ModelSpec mark at any size, drawn from its brand geometry. */
export function LogoMark({ x, y, size, tile = false }: { x: number; y: number; size: number; tile?: boolean }) {
  return (
    <g transform={`translate(${x} ${y}) scale(${size / 40})`}>
      {tile && <rect width={40} height={40} rx={3} fill="#0B1426" />}
      <MarkLines />
    </g>
  );
}

function MarkLines() {
  return (
    <>
      <line x1={6.5} y1={3} x2={6.5} y2={37.5} stroke="#F2C94C" strokeWidth={0.9} strokeLinecap="square" />
      <line x1={3} y1={34} x2={37} y2={34} stroke="#3FB68B" strokeWidth={2.2} strokeLinecap="square" />
      <path d="M11 29L16 11L21 23L26 11L31 29" fill="none" stroke="#FFFFFF" strokeWidth={1.5} strokeLinecap="round" strokeLinejoin="miter" />
      <g fill="#5AA9EC">
        {[
          [11, 29],
          [16, 11],
          [21, 23],
          [26, 11],
          [31, 29],
        ].map(([cx, cy]) => (
          <circle key={cx} cx={cx} cy={cy} r={1.9} />
        ))}
      </g>
    </>
  );
}

/** The lab's letter on a small pair of axes in the brand colours. */
export function MonogramMark({ text, x = 0, y = 0, size = 56 }: { text: string; x?: number; y?: number; size?: number }) {
  return (
    <g transform={`translate(${x} ${y}) scale(${size / 56})`}>
      <rect width={56} height={56} rx={6} fill={C.raised} />
      <line x1={9} x2={9} y1={6} y2={49} stroke={C.axisY} strokeWidth={1.2} />
      <line x1={6} x2={50} y1={46} y2={46} stroke={C.axisX} strokeWidth={2.6} />
      <Txt x={30} y={37} anchor="middle" size={text.length > 1 ? 24 : 30} weight={600} fill={C.ink}>
        {text}
      </Txt>
    </g>
  );
}

// ---------- watermark ----------

const CELL = { w: 116, h: 58 };

export const watermarkId = (uid: string) => `wm-${uid}`;

/** A checkerboard of the mark and the name. It sits inside the plotting area, under the data. */
export function WatermarkDefs({ uid }: { uid: string }) {
  const { w, h } = CELL;
  const word = (cx: number, cy: number) => (
    <text x={cx} y={cy + 4.2} textAnchor="middle" fontFamily={SANS} fontSize={12} fontWeight={700} letterSpacing={2} fill="#E8EEF8">
      MODELSPEC
    </text>
  );
  const mark = (cx: number, cy: number) => (
    <g transform={`translate(${cx - 15} ${cy - 15}) scale(0.75)`} strokeWidth={1}>
      <MarkLines />
    </g>
  );
  return (
    <pattern id={watermarkId(uid)} width={w * 2} height={h * 2} patternUnits="userSpaceOnUse">
      <g fill="#E8EEF8" opacity={0.014}>
        <rect width={w} height={h} />
        <rect x={w} y={h} width={w} height={h} />
      </g>
      <g opacity={0.085}>
        {mark(w / 2, h / 2)}
        {mark(w * 1.5, h * 1.5)}
      </g>
      <g opacity={0.05}>
        {word(w * 1.5, h / 2)}
        {word(w / 2, h * 1.5)}
      </g>
    </pattern>
  );
}

/**
 * Plot background with the watermark. `over` draws only the pattern, for heatmaps:
 * their cells cover the background, so the mark goes on the fills and under the numbers.
 */
export function Watermark({ x, y, w, h, over = false }: Box & { over?: boolean }) {
  const { uid } = usePlot();
  return (
    <>
      {!over && <rect x={x} y={y} width={w} height={h} fill="#0A0F19" />}
      <rect x={x} y={y} width={w} height={h} fill={`url(#${watermarkId(uid)})`} pointerEvents="none" />
    </>
  );
}

// ---------- axes ----------

interface AxisSpec {
  scale: Scale;
  ticks: number[];
  format: (v: number) => string;
  label?: string;
  grid?: boolean;
  /** Values called out on the axis, in pixels. Tick labels under a tag are left out. */
  tags?: { at: number; text: string; color: string }[];
}

const TAG_CHAR = 6.5;
const tagWidth = (text: string) => text.length * TAG_CHAR + 10;

/** Axes in the colours and proportions of the mark: a thin yellow line and a heavier green base. */
export function Axes({ box, x, y, size = 10.5 }: { box: Box; x?: AxisSpec; y?: AxisSpec; size?: number }) {
  const base = box.y + box.h;
  return (
    <g>
      {y?.ticks.map((t) => (
        <g key={`y${t}`}>
          {y.grid !== false && <line x1={box.x} x2={box.x + box.w} y1={y.scale(t)} y2={y.scale(t)} stroke={C.grid} />}
          {!y.tags?.some((g) => Math.abs(g.at - y.scale(t)) < 15) && (
            <Txt x={box.x - 8} y={y.scale(t) + size * 0.35} anchor="end" mono size={size} fill={C.ink3}>
              {y.format(t)}
            </Txt>
          )}
        </g>
      ))}
      {x?.ticks.map((t) => (
        <g key={`x${t}`}>
          {x.grid !== false && <line x1={x.scale(t)} x2={x.scale(t)} y1={box.y} y2={base} stroke={C.grid} />}
          {!x.tags?.some((g) => Math.abs(g.at - x.scale(t)) < (tagWidth(g.text) + x.format(t).length * size * 0.6) / 2 + 3) && (
            <Txt x={x.scale(t)} y={base + 8 + size} anchor="middle" mono size={size} fill={C.ink3}>
              {x.format(t)}
            </Txt>
          )}
        </g>
      ))}
      <AxisLines box={box} />
      {y?.label && (
        <Txt x={box.x + 8} y={box.y + 14} size={size + 0.5} fill={C.ink3} halo="#0A0F19">
          {y.label}
        </Txt>
      )}
      {x?.label && (
        <Txt x={box.x + box.w} y={base + 22 + size * 1.25} anchor="end" size={size + 0.5} fill={C.ink3}>
          {x.label}
        </Txt>
      )}
      {y?.tags?.map((g) => <AxisTag key={`ty${g.text}${g.color}`} x={box.x} y={g.at} text={g.text} color={g.color} side="left" />)}
      {x?.tags?.map((g) => <AxisTag key={`tx${g.text}${g.color}`} x={g.at} y={base} text={g.text} color={g.color} side="bottom" />)}
    </g>
  );
}

export function AxisLines({ box }: { box: Box }) {
  const base = box.y + box.h;
  return (
    <g>
      <line x1={box.x} x2={box.x} y1={box.y} y2={base + 4} stroke={C.axisY} strokeWidth={1} opacity={0.75} />
      <line x1={box.x - 4} x2={box.x + box.w} y1={base} y2={base} stroke={C.axisX} strokeWidth={2} opacity={0.9} />
    </g>
  );
}

export function Labels({ labels, color }: { labels: PlacedLabel[]; color: (key: string) => string }) {
  return (
    <g pointerEvents="none">
      {labels.map((l) => (
        <g key={l.key} className="fade">
          {l.leader && <line x1={l.leader[0]} y1={l.leader[1]} x2={l.leader[2]} y2={l.leader[3]} stroke={C.mute} strokeWidth={0.75} />}
          <Txt x={l.x} y={l.y} size={l.size} weight={l.weight} anchor={l.anchor} fill={color(l.key)} halo="#0A0F19">
            {l.text}
          </Txt>
        </g>
      ))}
    </g>
  );
}

/** A soft glow from a gradient, not a filter, so exports look the same in every viewer. */
export function Halo({ x, y, r, color, id, strength = 0.5 }: { x: number; y: number; r: number; color: string; id: string; strength?: number }) {
  const { uid } = usePlot();
  const gid = `halo-${id}-${uid}`;
  return (
    <g pointerEvents="none">
      <radialGradient id={gid}>
        <stop offset="0" stopColor={color} stopOpacity={strength} />
        <stop offset="0.45" stopColor={color} stopOpacity={strength * 0.32} />
        <stop offset="1" stopColor={color} stopOpacity={0} />
      </radialGradient>
      <circle cx={x} cy={y} r={r} fill={`url(#${gid})`} />
    </g>
  );
}

function AxisTag({ x, y, text, color, side }: { x: number; y: number; text: string; color: string; side: 'left' | 'bottom' }) {
  const w = tagWidth(text);
  const left = side === 'left' ? x - w - 3 : x - w / 2;
  const top = side === 'left' ? y - 8.5 : y + 5;
  return (
    <g pointerEvents="none">
      <rect x={left} y={top} width={w} height={17} rx={2.5} fill={color} />
      <Txt x={left + w / 2} y={top + 12.3} anchor="middle" mono size={10.5} weight={600} fill="#06121C">
        {text}
      </Txt>
    </g>
  );
}

/** A stated gap. Missing values always print their reason. */
export function MissingTag({ x, y, text, anchor = 'start' }: { x: number; y: number; text: string; anchor?: 'start' | 'middle' | 'end' }) {
  const w = text.length * 5.5 + 12;
  const left = anchor === 'start' ? x : anchor === 'end' ? x - w : x - w / 2;
  return (
    <g>
      <rect x={left} y={y - 8} width={w} height={16} rx={2.5} fill={C.bad} fillOpacity={0.1} stroke={C.bad} strokeOpacity={0.45} />
      <Txt x={left + w / 2} y={y + 3.6} anchor="middle" size={10} weight={500} fill="#FDA4B2">
        {text}
      </Txt>
    </g>
  );
}
