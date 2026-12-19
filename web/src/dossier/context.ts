import { model, type SampleSlug } from './data/models';
import { epochDate, listedAt, nearestRivals, priorOf, standings, type Standing } from './data/rank';
import type { CohortId, EpochId, LabId, Model } from './data/types';
import { C } from './plot/theme';

export type Shape = 'circle' | 'square' | 'triangle' | 'diamond';

export interface Rival {
  model: Model;
  slot: number;
  color: string;
  shape: Shape;
}

/** Everything a plot or a panel may read. Plots never reach around this object. */
export interface DossierCtx {
  focus: Model;
  epoch: EpochId;
  cohort: CohortId;
  asOf: string;
  listed: Model[];
  listedSlugs: Set<string>;
  standings: Standing[];
  me: Standing;
  tied: Standing[];
  tiedSlugs: Set<string>;
  rivals: Rival[];
  prior?: Model;
}

export const SLOTS: { color: string; shape: Shape }[] = [
  { color: C.rivals[0], shape: 'square' },
  { color: C.rivals[1], shape: 'triangle' },
  { color: C.rivals[2], shape: 'diamond' },
];

// A lab keeps its colour slot when the time machine moves, so a colour never changes owner without reason.
const LAB_SLOT: Partial<Record<LabId, number>> = { openai: 0, google: 1, qwen: 2, xai: 1, meta: 2, mistral: 0, deepseek: 2, anthropic: 0 };

export type Pins = (string | null)[];

export function automaticPins(focus: Model, epoch: EpochId, cohort: CohortId = 'frontier'): Pins {
  const pins: Pins = [null, null, null];
  for (const slug of nearestRivals(focus, listedAt(focus, epoch, cohort))) {
    const wanted = LAB_SLOT[model(slug).lab] ?? 0;
    const slot = pins[wanted] === null ? wanted : pins.indexOf(null);
    pins[slot] = slug;
  }
  return pins;
}

export function makeCtx(slug: SampleSlug, epoch: EpochId, pins: Pins | null, cohort: CohortId = 'frontier'): DossierCtx {
  const focus = model(slug);
  const pinnedSlugs = (pins ?? []).filter((s): s is string => Boolean(s));
  const listed = listedAt(focus, epoch, cohort, pinnedSlugs);
  const listedSlugs = new Set(listed.map((m) => m.slug));
  const table = standings(listed);
  // Headline rank, percentile, and ties always evaluate over all scored models at this epoch so display cohort filters never shift published standing.
  const fullTable = cohort === 'all' ? table : standings(listedAt(focus, epoch, 'all'));
  const me = fullTable.find((s) => s.model.slug === slug) ?? table.find((s) => s.model.slug === slug)!;
  const tiedSlugs = new Set(me.tiedWith);
  const chosen = pins ?? automaticPins(focus, epoch, cohort);
  const prior = priorOf(focus);
  return {
    focus,
    epoch,
    cohort,
    asOf: epochDate(focus, epoch),
    listed,
    listedSlugs,
    standings: table,
    me,
    tied: fullTable.filter((s) => tiedSlugs.has(s.model.slug)),
    tiedSlugs,
    rivals: chosen.flatMap((s, slot) => (s && listedSlugs.has(s) ? [{ model: model(s), slot, ...SLOTS[slot] }] : [])),
    prior: prior && listedSlugs.has(prior.slug) ? prior : undefined,
  };
}

export const rivalOf = (ctx: DossierCtx, slug: string): Rival | undefined => ctx.rivals.find((r) => r.model.slug === slug);
