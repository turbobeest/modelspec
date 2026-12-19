export type LabId = string;

export type CategoryId = 'reasoning' | 'coding' | 'math' | 'knowledge' | 'instruction' | 'multilingual';

export type EpochId = 'launch' | 'today';

export type CohortId = 'frontier' | 'recent' | 'all';

/** A value is measured with an interval, or it says why it is missing. There is no default number. */
export type Measured =
  | { state: 'measured'; value: number; ci: number }
  | { state: 'unverified' }
  | { state: 'not_disclosed' }
  | { state: 'not_applicable'; why: string };

export type MissingState = Exclude<Measured['state'], 'measured'>;

export interface Model {
  id: string;
  slug: string;
  name: string;
  short: string;
  lab: LabId;
  labName: string;
  released: string;
  price: { in: number; out: number };
  hasPrice: boolean;
  weights: 'open' | 'closed';
  window: number;
  maxOutput: number | null;
  inputModalities: string[];
  outputModalities: string[];
  prior?: string;
  simulated: false;
}

export interface Benchmark {
  id: string;
  name: string;
  version: string;
  publisher: string;
  /** Date of the last check, or null when unknown. */
  verified: string | null;
  unit: '%' | 'Elo';
}
