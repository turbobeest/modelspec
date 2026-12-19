import type { ReactElement } from 'react';
import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import type { DossierCtx } from '../context';
import { FONT_CSS } from './fontCss';
import type { PlotDef } from '../plot/def';
import { dossierUrl, PlotFrame } from '../plot/Frame';
import { frameWidth } from './fit';
import { SummaryCard } from './SummaryCard';

export type ExportKind = 'summary' | 'plot';

export interface Size {
  id: string;
  label: string;
  /** Null keeps the plot's own height. */
  aspect: number | null;
}

const WIDTH = 1200;
const WIDE: Size = { id: 'wide', label: '1200 × 675, X and Slack', aspect: 1200 / 675 };
const LINKEDIN: Size = { id: 'linkedin', label: '1200 × 627, LinkedIn', aspect: 1200 / 627 };
const FULL: Size = { id: 'full', label: 'Full height, documents', aspect: null };
export const SIZES: Record<ExportKind, Size[]> = { summary: [WIDE, LINKEDIN], plot: [WIDE, LINKEDIN, FULL] };

export interface Picture {
  svg: Blob;
  width: number;
  height: number;
  name: string;
}

/** Draws in a separate React root, so an export never disturbs the page. */
function markup(node: ReactElement, width: number, height: number | null, note: string): { text: string; height: number } {
  const host = document.createElement('div');
  const root = createRoot(host, { identifierPrefix: 'export' });
  flushSync(() => root.render(node));
  const svg = host.querySelector('svg')!.cloneNode(true) as SVGSVGElement;
  root.unmount();
  const box = svg.viewBox.baseVal;
  const finalHeight = height ?? Math.round((box.height * width) / box.width);
  svg.setAttribute('width', String(width));
  svg.setAttribute('height', String(finalHeight));
  svg.removeAttribute('style');
  const ns = 'http://www.w3.org/2000/svg';
  const style = document.createElementNS(ns, 'style');
  style.textContent = FONT_CSS;
  const desc = document.createElementNS(ns, 'desc');
  desc.textContent = note;
  svg.prepend(desc, style);
  return { text: new XMLSerializer().serializeToString(svg), height: finalHeight };
}

export function draw(kind: ExportKind, size: Size, ctx: DossierCtx, def: PlotDef, variant: string): Picture {
  const height = size.aspect && Math.round(WIDTH / size.aspect);
  const frame = size.aspect ? frameWidth(def, ctx, variant, size.aspect) : Math.max(1040, def.minWidth ?? 0);
  const node =
    kind === 'summary' ? (
      <SummaryCard ctx={ctx} def={def} variant={variant} width={WIDTH} height={height!} />
    ) : (
      <PlotFrame def={def} ctx={ctx} variant={variant} width={frame} height={size.aspect ? frame / size.aspect : undefined} />
    );
  const out = markup(node, WIDTH, height, `ModelSpec, ${dossierUrl(ctx)}, ${ctx.asOf}.`);
  return {
    svg: new Blob([out.text], { type: 'image/svg+xml' }),
    width: WIDTH,
    height: out.height,
    name: `modelspec-${ctx.focus.slug}-${kind === 'summary' ? 'summary' : def.id}-${ctx.asOf}`,
  };
}

export async function toPng(picture: Picture, scale: number): Promise<Blob> {
  const url = URL.createObjectURL(picture.svg);
  try {
    const img = new Image();
    img.src = url;
    await img.decode();
    const canvas = document.createElement('canvas');
    canvas.width = picture.width * scale;
    canvas.height = picture.height * scale;
    const pen = canvas.getContext('2d')!;
    // Safari can paint an SVG before its embedded fonts are ready, so the second pass is the one that counts.
    pen.drawImage(img, 0, 0, canvas.width, canvas.height);
    await new Promise((r) => setTimeout(r, 40));
    pen.drawImage(img, 0, 0, canvas.width, canvas.height);
    return await new Promise((ok, fail) => canvas.toBlob((b) => (b ? ok(b) : fail(new Error('The browser could not encode the PNG.'))), 'image/png'));
  } finally {
    URL.revokeObjectURL(url);
  }
}
