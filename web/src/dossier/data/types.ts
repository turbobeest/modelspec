export type LabId = 'anthropic' | 'openai' | 'google' | 'xai' | 'deepseek' | 'meta' | 'mistral' | 'qwen' | 'simulated';

export type CategoryId = 'reasoning' | 'coding' | 'math' | 'knowledge' | 'instruction' | 'multilingual';

export type EpochId = 'launch' | 'today' | 'plus6';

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
  released: string;
  price: { in: number; out: number };
  weights: 'open' | 'closed';
  window: number;
  prior?: string;
  simulated: boolean;
  /** Generator inputs for the synthetic sample. The interface never reads these. */
  latent: { composite: number; offsets: number[]; agentic: number; vision: number | null; context: number };
}

export interface Benchmark {
  id: string;
  name: string;
  version: string;
  publisher: string;
  /** Date of the last two-key check. Null when the source does not exist yet. */
  verified: string | null;
  unit: '%' | 'Elo';
}
