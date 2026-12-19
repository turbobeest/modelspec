import { createContext, useCallback, useContext, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';

export interface TipData {
  title: string;
  sub?: string;
  rows: { k: string; v: string; tone?: 'good' | 'bad' | 'focus' | 'muted' }[];
  note?: string;
}

export interface Hit {
  key: string;
  x: number;
  y: number;
  /** Set for cells and rows. A hit without a size is a point. */
  w?: number;
  h?: number;
  slug?: string;
  tip: TipData;
}

export interface TipAt {
  x: number;
  y: number;
  data: TipData;
}

export interface PlotUi {
  /** True on the page. Exports are still images, so they draw no hover layer and no transitions. */
  live: boolean;
  uid: string;
  showTip: (tip: TipAt | null) => void;
  onPick?: (slug: string) => void;
}

export const PlotUiContext = createContext<PlotUi>({ live: false, uid: 'x', showTip: () => {} });
export const usePlot = () => useContext(PlotUiContext);

// One hovered model for the whole page, so the rail and the plot light up together.
let hovered: string | null = null;
const listeners = new Set<() => void>();
export function setHovered(slug: string | null) {
  if (slug === hovered) return;
  hovered = slug;
  listeners.forEach((fn) => fn());
}
const subscribe = (fn: () => void) => {
  listeners.add(fn);
  return () => void listeners.delete(fn);
};
export function useHovered(): string | null {
  const { live } = usePlot();
  const value = useSyncExternalStore(subscribe, () => hovered, () => null);
  return live ? value : null;
}
export const useHoveredAnywhere = () => useSyncExternalStore(subscribe, () => hovered);

/** Moves with a transition on the page, and uses a plain SVG attribute in exports so every viewer can read it. */
export function Move({ x, y, children, className = '', opacity }: { x: number; y: number; children: ReactNode; className?: string; opacity?: number }) {
  const { live } = usePlot();
  return live ? (
    <g className={`mv ${className}`} style={{ transform: `translate(${x}px, ${y}px)`, opacity }}>
      {children}
    </g>
  ) : (
    <g transform={`translate(${x.toFixed(2)} ${y.toFixed(2)})`} opacity={opacity}>
      {children}
    </g>
  );
}

/**
 * One transparent target over a plotting area. The pointer finds the nearest mark or the cell under it,
 * and the arrow keys step through the same marks.
 */
export function HitLayer({ hits, area, label, reach = 30 }: { hits: Hit[]; area: { x: number; y: number; w: number; h: number }; label: string; reach?: number }) {
  const { live, showTip, onPick } = usePlot();
  const ref = useRef<SVGRectElement>(null);
  const [active, setActive] = useState<string | null>(null);

  const activate = useCallback(
    (hit: Hit | null) => {
      setActive(hit?.key ?? null);
      setHovered(hit?.slug ?? null);
      const rect = ref.current?.getBoundingClientRect();
      const frame = ref.current?.ownerSVGElement?.parentElement?.getBoundingClientRect();
      if (!hit || !rect || !frame) return showTip(null);
      const cx = hit.w ? hit.x + hit.w / 2 : hit.x;
      const cy = hit.h ? hit.y + hit.h / 2 : hit.y;
      showTip({ x: rect.left - frame.left + cx - area.x, y: rect.top - frame.top + cy - area.y, data: hit.tip });
    },
    [area.x, area.y, showTip],
  );

  if (!live) return null;

  const find = (px: number, py: number): Hit | null => {
    const cell = hits.find((h) => h.w && h.h && px >= h.x && px < h.x + h.w && py >= h.y && py < h.y + h.h);
    if (cell) return cell;
    let best: Hit | null = null;
    let min = reach;
    for (const h of hits) {
      if (h.w) continue;
      const d = Math.hypot(h.x - px, h.y - py);
      if (d < min) {
        min = d;
        best = h;
      }
    }
    return best;
  };

  const current = hits.find((h) => h.key === active);
  return (
    <>
      {current?.w && current.h ? (
        <rect x={current.x} y={current.y} width={current.w} height={current.h} fill="none" stroke="#E8EEF8" strokeWidth={1.25} pointerEvents="none" />
      ) : null}
      <rect
        ref={ref}
        x={area.x}
        y={area.y}
        width={Math.max(0, area.w)}
        height={Math.max(0, area.h)}
        fill="transparent"
        tabIndex={0}
        role="application"
        aria-label={`${label}. Use the arrow keys to read each mark.`}
        style={{ cursor: current?.slug && onPick ? 'pointer' : 'default', outlineOffset: 3 }}
        onPointerMove={(e) => {
          const r = e.currentTarget.getBoundingClientRect();
          const hit = find(area.x + ((e.clientX - r.left) / r.width) * area.w, area.y + ((e.clientY - r.top) / r.height) * area.h);
          if ((hit?.key ?? null) !== active) activate(hit);
        }}
        onPointerLeave={() => activate(null)}
        onBlur={() => activate(null)}
        onClick={() => current?.slug && onPick?.(current.slug)}
        onKeyDown={(e) => {
          const i = hits.findIndex((h) => h.key === active);
          const next =
            e.key === 'ArrowRight' || e.key === 'ArrowDown'
              ? (i + 1) % hits.length
              : e.key === 'ArrowLeft' || e.key === 'ArrowUp'
                ? (i - 1 + hits.length) % hits.length
                : e.key === 'Home'
                  ? 0
                  : e.key === 'End'
                    ? hits.length - 1
                    : -1;
          if (next >= 0 && hits.length) {
            e.preventDefault();
            activate(hits[next]);
          } else if (e.key === 'Escape') activate(null);
          else if (e.key === 'Enter' && current?.slug) onPick?.(current.slug);
        }}
      />
    </>
  );
}
