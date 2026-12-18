import { MONO, SANS } from './theme';

const canvas = typeof document !== 'undefined' ? document.createElement('canvas').getContext('2d') : null;
const cache = new Map<string, number>();

/** Width of the text in the real font. Condensed text is close to 0.91 of the normal width. */
export function textWidth(text: string, size: number, weight = 400, mono = false, narrow = false): number {
  const key = `${weight}|${mono ? 'm' : 's'}|${text}`;
  let w = cache.get(key);
  if (w === undefined) {
    if (canvas) {
      canvas.font = `${weight} 100px ${mono ? MONO : SANS}`;
      w = canvas.measureText(text).width / 100;
    } else {
      w = text.length * (mono ? 0.6 : 0.54);
    }
    cache.set(key, w);
  }
  return w * size * (narrow ? 0.91 : 1);
}

export function wrap(text: string, width: number, size: number, weight = 400): string[] {
  const lines: string[] = [];
  let line = '';
  for (const word of text.split(' ')) {
    const next = line ? `${line} ${word}` : word;
    if (line && textWidth(next, size, weight) > width) {
      lines.push(line);
      line = word;
    } else line = next;
  }
  if (line) lines.push(line);
  return lines;
}

// ---------- label placement ----------

export interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
  /** Printed words, which a leader line must not cross. */
  text?: boolean;
}

export interface LabelRequest {
  key: string;
  text: string;
  x: number;
  y: number;
  /** Clear distance around the mark. */
  r: number;
  size: number;
  weight?: number;
  /** A required label takes its least bad position. Others are dropped when nothing fits. */
  required?: boolean;
}

export interface PlacedLabel {
  key: string;
  text: string;
  x: number;
  y: number;
  anchor: 'start' | 'middle' | 'end';
  size: number;
  weight: number;
  leader?: Line;
}

type Line = [x1: number, y1: number, x2: number, y2: number];

const overlap = (a: Box, b: Box) =>
  Math.max(0, Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x)) * Math.max(0, Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y));

const covered = (box: Box, by: Box[]) => by.reduce((sum, b) => sum + overlap(box, b), 0);

const distance = (box: Box, x: number, y: number) => Math.hypot(Math.max(box.x - x, 0, x - box.x - box.w), Math.max(box.y - y, 0, y - box.y - box.h));

/** Where a guide from the y-axis to a mark ends. It stops before the mark's own name when the name stands to the left. */
export function guideEnd(labels: PlacedLabel[], key: string, mark: number, from: number): number {
  const name = labels.find((l) => l.key === key && l.anchor === 'end' && !l.leader);
  return Math.max(from, name ? name.x - textWidth(name.text, name.size, name.weight) - 5 : mark);
}

/** Where `Axes` prints the y label inside the plot, so that model names can keep off it. */
export const yLabelBox = (plot: Box, label: string): Box => ({ x: plot.x + 6, y: plot.y + 2, w: textWidth(label, 11) + 6, h: 15, text: true });

/** The first candidate that covers nothing, or the one that covers least. */
export function freest(candidates: Box[], taken: Box[]): Box {
  return candidates.reduce((best, c) => (covered(c, taken) < covered(best, taken) ? c : best));
}

const DIRECTIONS: [dx: number, dy: number, anchor: PlacedLabel['anchor']][] = [
  [1, 0, 'start'],
  [-1, 0, 'end'],
  [0, -1, 'middle'],
  [0, 1, 'middle'],
  [0.8, -0.8, 'start'],
  [0.8, 0.8, 'start'],
  [-0.8, -0.8, 'end'],
  [-0.8, 0.8, 'end'],
];
/** Extra angles for names that must be shown and need a leader line to reach free space. */
const STEEP: typeof DIRECTIONS = [
  [0.45, -0.95, 'start'],
  [-0.45, -0.95, 'end'],
  [0.45, 0.95, 'start'],
  [-0.45, 0.95, 'end'],
];

/** A leader line as small boxes, so labels and leaders keep off each other. */
const along = ([x1, y1, x2, y2]: Line): Box[] =>
  [0, 0.25, 0.5, 0.75, 1].map((t) => ({ x: x1 + (x2 - x1) * t - 1.5, y: y1 + (y2 - y1) * t - 1.5, w: 3, h: 3 }));

const side = (ax: number, ay: number, bx: number, by: number, x: number, y: number) => Math.sign((bx - ax) * (y - ay) - (by - ay) * (x - ax));
const cross = ([ax, ay, bx, by]: Line, [cx, cy, dx, dy]: Line) =>
  side(ax, ay, bx, by, cx, cy) !== side(ax, ay, bx, by, dx, dy) && side(cx, cy, dx, dy, ax, ay) !== side(cx, cy, dx, dy, bx, by);

/**
 * Places the names in the given order. If a required name ends up in a bad spot, tries again with that name first,
 * and keeps the best result. On a tight (phone) plot only required labels may move away from their mark,
 * and after the first one even those are dropped when nothing fits, because the legend names them too.
 */
export function placeLabels(requests: LabelRequest[], marks: Box[], bounds: Box, tight = false): PlacedLabel[] {
  let order = requests;
  let best = place(order, marks, bounds, tight);
  for (let attempt = 0, last = best; attempt < 4 && last.worst; attempt++) {
    const { worst } = last;
    order = [worst, ...order.filter((q) => q !== worst)];
    last = place(order, marks, bounds, tight);
    if (last.cost < best.cost) best = last;
  }
  return best.labels;
}

const BAD = 20;

function place(requests: LabelRequest[], marks: Box[], bounds: Box, tight: boolean): { labels: PlacedLabel[]; cost: number; worst: LabelRequest | null } {
  const taken: Box[] = [...marks];
  const names: Box[] = marks.filter((m) => m.text);
  const leaders: Line[] = [];
  const out: PlacedLabel[] = [];
  let total = 0;
  let worst: { q: LabelRequest; cost: number } | null = null;
  for (const q of requests) {
    const weight = q.weight ?? 500;
    const w = textWidth(q.text, q.size, weight) + 2;
    const h = q.size * 1.18;
    let best: { cost: number; box: Box; label: PlacedLabel } | null = null;
    search: for (const reach of tight && !q.required ? [0] : q.required ? [0, 8, 17, 28, 42] : [0, 8, 17, 28]) {
      for (const [dx, dy, anchor] of q.required && reach ? [...DIRECTIONS, ...STEEP] : DIRECTIONS) {
        const d = q.r + 4 + reach;
        const cx = q.x + dx * d;
        const cy = q.y + dy * (d + h / 2);
        const left = anchor === 'start' ? cx : anchor === 'end' ? cx - w : cx - w / 2;
        const box = { x: left, y: cy - h / 2, w, h };
        const outside = box.x < bounds.x || box.y < bounds.y || box.x + w > bounds.x + bounds.w || box.y + h > bounds.y + bounds.h;
        const leader: PlacedLabel['leader'] = reach > 0 ? [q.x + dx * q.r, q.y + dy * q.r, q.x + dx * (d - 2), q.y + dy * (d - 2)] : undefined;
        const crossings = (leader ? along(leader) : []).reduce((sum, p) => sum + covered(p, names), 0) + covered(box, leaders.flatMap(along));
        const tangled = leader && leaders.some((l) => cross(l, leader));
        // A name belongs to the mark nearest to it, or to the one its leader touches.
        const misread = requests.some((o) => o !== q && (leader ? along(leader).some((p) => distance(p, o.x, o.y) < 8) : distance(box, o.x, o.y) < distance(box, q.x, q.y)));
        const cost = covered(box, taken) + crossings * 20 + (misread || tangled ? 40 : 0) + (outside ? 1e6 : 0) + reach * 0.4;
        if (!best || cost < best.cost) {
          best = { cost, box, label: { key: q.key, text: q.text, x: cx, y: cy + q.size * 0.35, anchor, size: q.size, weight, leader } };
        }
        if (cost <= reach * 0.4) break search;
      }
    }
    const limit = q.required ? (tight && out.length ? 14 : Infinity) : tight ? 1 : 14;
    if (!best || best.cost > limit) continue;
    if (q.required) {
      total += best.cost;
      if (best.cost > (worst?.cost ?? BAD)) worst = { q, cost: best.cost };
    }
    taken.push({ ...best.box, x: best.box.x - 4, w: best.box.w + 8 });
    names.push(best.box);
    if (best.label.leader) leaders.push(best.label.leader);
    out.push(best.label);
  }
  return { labels: out, cost: total, worst: worst?.q ?? null };
}
