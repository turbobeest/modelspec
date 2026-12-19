import { LIVE } from './liveStore';

export type FactState = 'verified' | 'unverified' | 'not_disclosed' | 'requires_contract' | 'not_offered';

export interface Source {
  n: number;
  title: string;
  url: string;
}

export interface Cell {
  value: string;
  state: FactState;
  source: number;
  /** Where on the source page the value was read. */
  region: string;
  checked: string;
}

export interface SpecFact extends Cell {
  id: string;
  label: string;
  detail?: string;
  wide?: boolean;
}

export interface Offering {
  provider: string;
  region: string;
  input: Cell;
  cached: Cell;
  output: Cell;
  batch: Cell;
  tiers: Cell;
  eu: Cell;
  retention: Cell;
  zeroRetention: Cell;
}

export interface Dossier {
  sources: Source[];
  links: { label: string; url: string }[];
  specs: SpecFact[];
  offerings: Offering[];
}

export const EMPTY_DOSSIER: Dossier = {
  sources: [],
  links: [],
  specs: [],
  offerings: [],
};

export function dossierFor(slug: string): Dossier {
  return LIVE.dossiers.get(slug) ?? EMPTY_DOSSIER;
}

/** Proxy so existing DOSSIERS[slug] lookups read live bundle data cleanly. */
export const DOSSIERS: Record<string, Dossier> = new Proxy({} as Record<string, Dossier>, {
  get(_target, prop: string) {
    return dossierFor(prop);
  },
});

export const FACT_STATES: Record<FactState, { label: string; meaning: string }> = {
  verified: { label: 'Verified', meaning: 'Recorded from an attributed primary source.' },
  unverified: { label: 'Unverified', meaning: 'Not yet verified against a primary source.' },
  not_disclosed: { label: 'Not disclosed', meaning: 'The provider has not published this value.' },
  requires_contract: { label: 'Needs a contract', meaning: 'Available only under an enterprise agreement.' },
  not_offered: { label: 'Not offered', meaning: 'This provider does not offer this option.' },
};
