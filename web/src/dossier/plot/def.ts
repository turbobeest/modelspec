import type { ComponentType } from 'react';
import type { DossierCtx, Shape } from '../context';

export type TabId = 'rank' | 'progress' | 'cost' | 'agentic' | 'safety';

export interface LegendItem {
  label: string;
  kind: 'focus' | 'ring' | 'glyph' | 'line' | 'band' | 'ramp' | 'missing' | 'whisker';
  color?: string;
  shape?: Shape;
  hollow?: boolean;
  dash?: boolean;
  /** For ramps: the colours from low to high, and the end labels. */
  stops?: string[];
  ends?: [string, string];
}

export interface BodyProps {
  ctx: DossierCtx;
  w: number;
  h: number;
  variant: string;
}

export interface TableView {
  head: string[];
  rows: string[][];
}

export interface PlotDef {
  id: string;
  tab: TabId;
  label: string;
  title: (ctx: DossierCtx, variant: string) => string;
  subtitle: (ctx: DossierCtx, variant: string) => string;
  /** Ids of every benchmark or source the plot reads. The frame prints their credits. */
  credits: (ctx: DossierCtx, variant: string) => string[];
  legend: (ctx: DossierCtx, variant: string) => LegendItem[];
  /** What is missing from this plot, in words. */
  gaps?: (ctx: DossierCtx, variant: string) => string | null;
  height: (w: number, ctx: DossierCtx) => number;
  minWidth?: number;
  variants?: { id: string; label: string }[];
  /** A reason string hides the plot and shows the reason in its place. */
  notApplicable?: (ctx: DossierCtx) => string | null;
  Body: ComponentType<BodyProps>;
  table: (ctx: DossierCtx, variant: string) => TableView;
}
