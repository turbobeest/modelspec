import { LIVE } from './liveStore';
import type { LabId, Model } from './types';

export type SampleSlug = string;

export function labInfo(lab: LabId): { name: string; mono: string } {
  return LIVE.labs[lab] ?? { name: lab, mono: lab.slice(0, 2).toUpperCase() || '?' };
}

/** Proxy so existing LABS[m.lab] lookups work dynamically for every live lab. */
export const LABS: Record<LabId, { name: string; mono: string }> = new Proxy(
  {} as Record<LabId, { name: string; mono: string }>,
  {
    get(_target, prop: string) {
      return labInfo(prop);
    },
    ownKeys() {
      return Object.keys(LIVE.labs);
    },
    getOwnPropertyDescriptor(_target, prop: string) {
      if (prop in LIVE.labs) {
        return { enumerable: true, configurable: true, value: LIVE.labs[prop] };
      }
      return undefined;
    },
  },
);

export function liveModels(): Model[] {
  return LIVE.models;
}

export function model(slug: string): Model {
  const found = LIVE.bySlug.get(slug) ?? LIVE.byId.get(slug);
  if (!found) throw new Error(`Unknown model: ${slug}`);
  return found;
}

export function maybeModel(slug: string): Model | undefined {
  return LIVE.bySlug.get(slug) ?? LIVE.byId.get(slug);
}

/** Featured quick-switch slugs derived from the top live models (never hardcoded synthetic data). */
export function featuredSlugs(limit = 3): string[] {
  return LIVE.models.slice(0, limit).map((m) => m.slug);
}
