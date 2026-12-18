import type { SampleSlug } from './models';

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

const D = { a: '2026-12-16', b: '2026-12-15', c: '2026-12-14', d: '2026-12-12' };

const cell = (value: string, source: number, region: string, checked = D.a, state: FactState = 'verified'): Cell => ({ value, source, region, checked, state });
const missing = (state: Exclude<FactState, 'verified'>, source: number, region: string, checked = D.b): Cell => ({
  value: { unverified: 'Unverified', not_disclosed: 'Not disclosed', requires_contract: 'Needs a contract', not_offered: 'Not offered' }[state],
  source,
  region,
  checked,
  state,
});

const CLAUDE_SOURCES: Source[] = [
  { n: 1, title: 'Claude docs, models overview', url: 'https://platform.claude.com/docs/en/models/overview' },
  { n: 2, title: 'Claude pricing', url: 'https://claude.com/pricing' },
  { n: 3, title: 'Anthropic commercial terms', url: 'https://www.anthropic.com/legal/commercial-terms' },
  { n: 4, title: 'Claude privacy center, data retention', url: 'https://privacy.claude.com/en/articles/7996866-how-long-do-you-store-my-organization-s-data' },
  { n: 5, title: 'Amazon Bedrock pricing', url: 'https://aws.amazon.com/bedrock/pricing/' },
  { n: 6, title: 'Amazon Bedrock, cross-region inference', url: 'https://docs.aws.amazon.com/bedrock/latest/userguide/cross-region-inference.html' },
  { n: 7, title: 'Amazon Bedrock, data protection', url: 'https://docs.aws.amazon.com/bedrock/latest/userguide/data-protection.html' },
  { n: 8, title: 'Google Vertex AI pricing', url: 'https://cloud.google.com/vertex-ai/generative-ai/pricing' },
  { n: 9, title: 'Google Vertex AI, Claude models', url: 'https://docs.cloud.google.com/vertex-ai/generative-ai/docs/partner-models/claude' },
];

interface ClaudePrices {
  row: string;
  in: string;
  out: string;
  cached: string;
  batch: string;
}

const claudeGlobal = (p: ClaudePrices): Offering => ({
  provider: 'Anthropic API',
  region: 'global',
  input: cell(p.in, 2, `API pricing table, ${p.row} row, input`),
  cached: cell(p.cached, 2, `API pricing table, ${p.row} row, cache read`),
  output: cell(p.out, 2, `API pricing table, ${p.row} row, output`),
  batch: cell(p.batch, 2, `Batch pricing table, ${p.row} row`),
  tiers: cell('Flat to 1M', 2, 'Long context pricing note'),
  eu: cell('False', 1, 'Regions note: the endpoint is global', D.b),
  retention: cell('30 days', 4, 'Commercial customers, first paragraph', D.b),
  zeroRetention: missing('requires_contract', 4, 'Zero data retention agreement section'),
});

const claudeVertex = (p: ClaudePrices, batch: string): Offering => ({
  provider: 'Google Vertex AI',
  region: 'global',
  input: cell(p.in, 8, `Partner models table, ${p.row} row, input`),
  cached: cell(p.cached, 8, `Partner models table, ${p.row} row, cache hit`),
  output: cell(p.out, 8, `Partner models table, ${p.row} row, output`),
  batch: cell(batch, 8, `Partner models table, ${p.row} row, batch`),
  tiers: cell('Flat to 1M', 8, 'Partner models table, footnotes'),
  eu: cell('False', 9, 'Endpoint section: global endpoint', D.c),
  retention: cell('0 days', 9, 'Data handling section', D.c),
  zeroRetention: cell('True', 9, 'Data handling section', D.c),
});

const claudeBedrock = (p: ClaudePrices): Offering => ({
  provider: 'AWS Bedrock',
  region: 'global cross-region',
  input: cell(p.in, 5, `Anthropic table, ${p.row} row, input`),
  cached: cell(p.cached, 5, `Anthropic table, ${p.row} row, cache read`),
  output: cell(p.out, 5, `Anthropic table, ${p.row} row, output`),
  batch: missing('not_offered', 5, `Anthropic table, ${p.row} row, batch`),
  tiers: cell('Flat to 1M', 5, 'Anthropic table, footnotes'),
  eu: cell('False', 6, 'Global cross-region inference section', D.c),
  retention: missing('not_disclosed', 7, 'Data protection page, full text', D.c),
  zeroRetention: missing('not_disclosed', 7, 'Data protection page, full text', D.c),
});

const claudeLicence: SpecFact = {
  id: 'licence',
  label: 'Commercial use and licence',
  ...cell('Allowed', 3, 'Section A, services', D.b),
  detail: 'Closed weights, under the Anthropic commercial terms. You own your outputs.',
};

const OPUS: Dossier = {
  sources: CLAUDE_SOURCES,
  links: [
    { label: 'Model page', url: 'https://www.anthropic.com/claude/opus' },
    { label: 'API docs', url: 'https://platform.claude.com/docs/en/models/overview' },
    { label: 'System card', url: 'https://www.anthropic.com/claude-opus-5-5-system-card' },
  ],
  specs: [
    { id: 'context', label: 'Context window', ...cell('1,000,000', 1, 'Comparison table, context window row'), detail: 'tokens, one price for the full window' },
    { id: 'output', label: 'Max output', ...cell('128,000', 1, 'Comparison table, max output row'), detail: 'tokens per response' },
    { id: 'modalities', label: 'Modalities', ...cell('Text, image, PDF in', 1, 'Comparison table, vision row'), detail: 'Text out' },
    { id: 'cutoff', label: 'Knowledge cutoff', ...missing('unverified', 1, 'Comparison table, training data row'), detail: 'One key has read a date. The second key has not confirmed it.' },
    { id: 'eu', label: 'EU data residency', ...cell('1 of 4 offerings', 6, 'Geographic cross-region inference section', D.c), detail: 'eu_resident is true on AWS Bedrock eu-central-1. A global endpoint never counts.' },
    { id: 'retention', label: 'Retention window', ...cell('0 to 30 days', 4, 'Commercial customers, first paragraph', D.b), detail: 'Zero retention is standard on one offering and needs a contract on the Anthropic API.' },
    { ...claudeLicence, wide: true },
  ],
  offerings: [
    claudeGlobal({ row: 'Opus 5.5', in: '$4.00', out: '$20.00', cached: '$0.20', batch: '$2.00 / $10.00' }),
    claudeVertex({ row: 'Opus 5.5', in: '$4.00', out: '$20.00', cached: '$0.40', batch: '' }, '$2.50 / $12.50'),
    claudeBedrock({ row: 'Opus 5.5', in: '$4.00', out: '$20.00', cached: '$0.20', batch: '' }),
    {
      ...claudeBedrock({ row: 'Opus 5.5', in: '$4.40', out: '$22.00', cached: '$0.22', batch: '' }),
      region: 'eu-central-1',
      eu: cell('True', 6, 'Geographic cross-region inference, EU profile', D.c),
    },
  ],
};

const FABLE: Dossier = {
  sources: CLAUDE_SOURCES,
  links: [
    { label: 'Model page', url: 'https://www.anthropic.com/claude/fable' },
    { label: 'API docs', url: 'https://platform.claude.com/docs/en/models/overview' },
    { label: 'System cards', url: 'https://www.anthropic.com/system-cards' },
  ],
  specs: [
    { id: 'context', label: 'Context window', ...cell('1,000,000', 1, 'Comparison table, context window row'), detail: 'tokens, one price for the full window' },
    { id: 'output', label: 'Max output', ...cell('128,000', 1, 'Comparison table, max output row'), detail: 'tokens per response' },
    { id: 'modalities', label: 'Modalities', ...cell('Text, image, PDF in', 1, 'Comparison table, vision row'), detail: 'Text out' },
    { id: 'cutoff', label: 'Knowledge cutoff', ...cell('June 2026', 1, 'Comparison table, training data row'), detail: 'Last month of reliable knowledge' },
    { id: 'eu', label: 'EU data residency', ...missing('unverified', 6, 'Geographic cross-region inference section', D.c), detail: 'No EU offering has passed both keys yet. A global endpoint never counts.' },
    { id: 'retention', label: 'Retention window', ...cell('0 to 30 days', 4, 'Commercial customers, first paragraph', D.b), detail: 'Zero retention is standard on one offering and needs a contract on the Anthropic API.' },
    { ...claudeLicence, wide: true },
  ],
  offerings: [
    claudeGlobal({ row: 'Fable 5.2', in: '$10.00', out: '$50.00', cached: '$0.50', batch: '$5.00 / $25.00' }),
    claudeVertex({ row: 'Fable 5.2', in: '$10.00', out: '$50.00', cached: '$1.00', batch: '' }, '$5.00 / $25.00'),
    claudeBedrock({ row: 'Fable 5.2', in: '$10.00', out: '$50.00', cached: '$0.50', batch: '' }),
  ],
};

const usHost = (provider: string, source: number, pin: string, pout: string, cached: Cell): Offering => ({
  provider,
  region: 'us',
  input: cell(pin, source, 'Serverless pricing table, DeepSeek V4 row, input'),
  cached,
  output: cell(pout, source, 'Serverless pricing table, DeepSeek V4 row, output'),
  batch: missing('unverified', source, 'Batch pricing note', D.d),
  tiers: cell('Flat to 1M', source, 'Serverless pricing table, footnotes'),
  eu: cell('False', source, 'Regions note: US only', D.d),
  retention: missing('unverified', source, 'Data handling page', D.d),
  zeroRetention: missing('unverified', source, 'Data handling page', D.d),
});

const DEEPSEEK: Dossier = {
  sources: [
    { n: 1, title: 'Hugging Face model card', url: 'https://huggingface.co/deepseek-ai/DeepSeek-V4-Pro' },
    { n: 2, title: 'Hugging Face, LICENSE file', url: 'https://huggingface.co/deepseek-ai/DeepSeek-V4-Pro/blob/main/LICENSE' },
    { n: 3, title: 'DeepSeek API pricing', url: 'https://api-docs.deepseek.com/quick_start/pricing/' },
    { n: 4, title: 'Alibaba Model Studio pricing', url: 'https://www.alibabacloud.com/help/en/model-studio/model-pricing' },
    { n: 5, title: 'Together AI pricing', url: 'https://www.together.ai/pricing' },
    { n: 6, title: 'Fireworks AI pricing', url: 'https://fireworks.ai/pricing' },
  ],
  links: [
    { label: 'Hugging Face', url: 'https://huggingface.co/deepseek-ai/DeepSeek-V4-Pro' },
    { label: 'API docs', url: 'https://api-docs.deepseek.com/' },
    { label: 'Lab page', url: 'https://www.deepseek.com/' },
  ],
  specs: [
    { id: 'context', label: 'Context window', ...cell('1,000,000', 1, 'Model summary table, context length'), detail: 'tokens on the DeepSeek API' },
    { id: 'output', label: 'Max output', ...cell('384,000', 3, 'Models table, max output row'), detail: 'tokens per response' },
    { id: 'modalities', label: 'Modalities', ...cell('Text in', 1, 'Model card, introduction'), detail: 'Text out. No image, audio or PDF input.' },
    { id: 'cutoff', label: 'Knowledge cutoff', ...missing('not_disclosed', 1, 'Model card, full text'), detail: 'Both keys read the model card and found no date.' },
    { id: 'eu', label: 'EU data residency', ...missing('unverified', 4, 'Regions table', D.d), detail: 'No hosted EU offering has passed both keys. If you host the weights, you choose the region.' },
    { id: 'retention', label: 'Retention window', ...missing('not_disclosed', 3, 'API docs, full text', D.b), detail: 'DeepSeek states no retention window for API traffic.' },
    {
      id: 'licence',
      label: 'Commercial use and licence',
      ...cell('Allowed, MIT', 2, 'LICENSE file, full text', D.b),
      detail: 'Open weights on Hugging Face. 1.6T parameters in total, 49B active per token.',
      wide: true,
    },
  ],
  offerings: [
    {
      provider: 'DeepSeek API',
      region: 'global',
      input: cell('$0.435', 3, 'Pricing table, input (cache miss) row'),
      cached: cell('$0.044', 3, 'Pricing table, input (cache hit) row'),
      output: cell('$0.87', 3, 'Pricing table, output row'),
      batch: missing('not_offered', 3, 'Pricing table, full text'),
      tiers: cell('Flat to 1M', 3, 'Pricing table, footnotes'),
      eu: missing('not_disclosed', 3, 'API docs, full text', D.b),
      retention: missing('not_disclosed', 3, 'API docs, full text', D.b),
      zeroRetention: missing('not_disclosed', 3, 'API docs, full text', D.b),
    },
    {
      provider: 'Alibaba Model Studio',
      region: 'ap-southeast-1',
      input: cell('$0.55', 4, 'DeepSeek table, input, first tier'),
      cached: cell('$0.11', 4, 'DeepSeek table, cached input'),
      output: cell('$1.10', 4, 'DeepSeek table, output, first tier'),
      batch: cell('$0.28 / $0.55', 4, 'DeepSeek table, batch'),
      tiers: cell('Over 128K: $1.10 / $2.20', 4, 'DeepSeek table, second tier'),
      eu: cell('False', 4, 'Regions table', D.d),
      retention: missing('unverified', 4, 'Data security page', D.d),
      zeroRetention: missing('unverified', 4, 'Data security page', D.d),
    },
    usHost('Together AI', 5, '$0.60', '$1.20', missing('not_offered', 5, 'Serverless pricing table', D.d)),
    usHost('Fireworks AI', 6, '$0.56', '$1.12', cell('$0.28', 6, 'Serverless pricing table, cached input')),
  ],
};

export const DOSSIERS: Record<SampleSlug, Dossier> = {
  'claude-opus-5-5': OPUS,
  'claude-fable-5-2': FABLE,
  'deepseek-v4': DEEPSEEK,
};

export const FACT_STATES: Record<FactState, { label: string; meaning: string }> = {
  verified: { label: 'Two keys agree', meaning: 'Both keys read the same value from the cited region.' },
  unverified: { label: 'Unverified', meaning: 'The second key has not confirmed a value, so the page shows none.' },
  not_disclosed: { label: 'Not disclosed', meaning: 'Both keys read the source and found no statement.' },
  requires_contract: { label: 'Needs a contract', meaning: 'Both keys agree that the provider offers this only under a signed agreement.' },
  not_offered: { label: 'Not offered', meaning: 'Both keys agree that the source lists no such price.' },
};
