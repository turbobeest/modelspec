import type { DossierCtx } from '../context';
import type { PlotDef } from '../plot/def';
import { frameLayout } from '../plot/Frame';

/** The least height a plot still reads at. Tables and heatmaps need their rows, so they hardly shrink. */
const leastHeight = (def: PlotDef, ctx: DossierCtx, w: number) => def.height(w, ctx) * (def.minWidth ? 0.95 : 0.72);

/** Width to draw the whole frame at, so that the plot fits a fixed shape. The image then scales to its size. */
export function frameWidth(def: PlotDef, ctx: DossierCtx, variant: string, aspect: number): number {
  let width = Math.max(1000, def.minWidth ?? 0);
  for (; width < 2000; width += 20) {
    const height = width / aspect;
    const L = frameLayout({ def, ctx, variant, width, height });
    if (L.bodyH >= leastHeight(def, ctx, L.inner) && L.bodyY + L.bodyH <= L.creditsY) break;
  }
  return width;
}

/** Scale for a plot body that shares a card with other content. */
export function bodyScale(def: PlotDef, ctx: DossierCtx, w: number, h: number): number {
  let width = Math.max(w, def.minWidth ?? 0);
  while (width < 2400 && (h * width) / w < leastHeight(def, ctx, width)) width += 20;
  return w / width;
}
