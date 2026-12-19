import type { Benchmark, LabId, Measured, Model } from './types';
import type { Cell, Dossier, FactState, Offering, Source, SpecFact } from './facts';
import type { Editorial } from './copy';

export interface LiveScoreRecord {
  value: number;
  ci: number | null;
  verified: string | null;
  as_of?: string | null;
  source: string | null;
  kind: 'verified' | 'reported';
}

export interface LiveOfferingRecord {
  provider: string;
  region: string;
  input: number | null;
  cached: number | null;
  output: number | null;
  batch_in: number | null;
  batch_out: number | null;
  eu_resident: boolean | null;
  zero_retention: boolean | null;
  retention_days: number | null;
  source_url: string;
  checked: string;
}

export interface LiveEditorialNuance {
  summary: string;
  strengths: string[];
  caveats: string[];
  notes: string[];
  overrides: Record<string, string>;
  author: string;
  updated_at: string;
}

export interface LiveModelRecord {
  id: string;
  slug: string;
  name: string;
  lab: string;
  lab_name: string;
  released: string;
  status: string;
  weights: 'open' | 'closed';
  window: number | null;
  max_output: number | null;
  input_modalities: string[];
  output_modalities: string[];
  cutoff: string;
  license_type: string;
  commercial_use: string;
  price: { in: number; out: number } | null;
  offerings: LiveOfferingRecord[];
  links: { label: string; url: string }[];
  scores: Record<string, LiveScoreRecord>;
  synopsis: string;
  editorial_nuance: LiveEditorialNuance | null;
}

export interface LiveBenchmarkRecord {
  id: string;
  name: string;
  category: string;
  standing: string;
  version: string;
  publisher: string;
  unit: string;
  lower_is_better: boolean;
}

export interface LiveDossierBundle {
  schema_version: number;
  generated_on: string;
  price_blend: {
    input_tokens: number;
    output_tokens: number;
    ratio_label: string;
  };
  composite_formula: string;
  hidden_panels: string[];
  benchmarks: Record<string, LiveBenchmarkRecord>;
  models: LiveModelRecord[];
}

const BENCH_ALIASES: Record<string, string> = {
  gpqa: 'gpqa',
  gpqa_diamond: 'gpqa',
  hle: 'hle',
  humanitys_last_exam: 'hle',
  swe_pro: 'swe_pro',
  swe_bench_pro: 'swe_pro',
  lcb_pro: 'lcb_pro',
  livecodebench_pro: 'lcb_pro',
  aime: 'aime',
  aime_2026: 'aime',
  frontiermath: 'frontiermath',
  mmlu_pro: 'mmlu_pro',
  simpleqa: 'simpleqa',
  simpleqa_verified: 'simpleqa',
  ifbench: 'ifbench',
  ifeval: 'ifeval',
  mmmlu: 'mmmlu',
  mgsm: 'mgsm',
  swe_verified: 'swe_verified',
  swe_bench_verified: 'swe_verified',
  terminal: 'terminal',
  terminal_bench_4_1: 'terminal',
  osworld: 'osworld',
  webarena: 'webarena',
  browsecomp: 'browsecomp',
  mmmu_pro: 'mmmu_pro',
  mathvista: 'mathvista',
  chartqa: 'chartqa',
  docvqa: 'docvqa',
  arena_text: 'arena_text',
  arena_elo_text: 'arena_text',
  arena_vision: 'arena_vision',
  arena_elo_vision: 'arena_vision',
  ruler: 'ruler',
  needlebench: 'needlebench',
  harmbench: 'harmbench',
  xstest: 'xstest',
  airbench: 'airbench',
  air_bench_2024: 'airbench',
};

export function canonicalBenchId(raw: string): string {
  return BENCH_ALIASES[raw.toLowerCase()] ?? raw.toLowerCase();
}

export interface LiveState {
  hydrated: boolean;
  generatedOn: string;
  priceBlend: { input_tokens: number; output_tokens: number; ratio_label: string };
  compositeFormula: string;
  labs: Record<LabId, { name: string; mono: string }>;
  models: Model[];
  bySlug: Map<string, Model>;
  byId: Map<string, Model>;
  benchmarks: Map<string, Benchmark>;
  scores: Map<string, Measured>;
  scoresBySlug: Map<string, Map<string, Measured>>;
  dossiers: Map<string, Dossier>;
  synopses: Map<string, string>;
  editorial: Map<string, Editorial | null>;
}

const DEFAULT_BENCHES: [string, string, string, string, '%' | 'Elo'][] = [
  ['gpqa', 'GPQA Diamond', '198 items', 'Rein et al.', '%'],
  ['hle', "Humanity's Last Exam", '2,500 items', 'CAIS & Scale AI', '%'],
  ['swe_pro', 'SWE-bench Pro', 'Release', 'Scale AI', '%'],
  ['lcb_pro', 'LiveCodeBench', 'Release', 'LiveCodeBench', '%'],
  ['aime', 'AIME', 'Competition math', 'MAA', '%'],
  ['frontiermath', 'FrontierMath', 'Tiers 1-3', 'Epoch AI', '%'],
  ['mmlu_pro', 'MMLU-Pro', '12,032 items', 'TIGER Lab', '%'],
  ['simpleqa', 'SimpleQA Verified', '1,000 items', 'Google DeepMind', '%'],
  ['ifbench', 'IFBench', '300 items', 'Ai2 & UW', '%'],
  ['ifeval', 'IFEval', 'Instruction following', 'Google Research', '%'],
  ['mmmlu', 'MMMLU', 'Multilingual', 'OpenAI', '%'],
  ['mgsm', 'MGSM', '250 items', 'Google Research', '%'],
  ['swe_verified', 'SWE-bench Verified', '500 items', 'OpenAI & Princeton NLP', '%'],
  ['terminal', 'Terminal-Bench 4.1', 'v4.1', 'Stanford, Harbor, Laude', '%'],
  ['osworld', 'OSWorld', '369 tasks', 'HKU, Salesforce, CMU', '%'],
  ['webarena', 'WebArena', '812 tasks', 'CMU', '%'],
  ['browsecomp', 'BrowseComp', '1,266 items', 'OpenAI', '%'],
  ['mmmu_pro', 'MMMU-Pro', '3,460 items', 'MMMU Team', '%'],
  ['mathvista', 'MathVista', '6,141 items', 'UCLA, UW, Microsoft', '%'],
  ['chartqa', 'ChartQA', 'Chart reasoning', 'Masry et al.', '%'],
  ['docvqa', 'DocVQA', 'Document QA', 'CVC & IIIT Hyderabad', '%'],
  ['arena_text', 'Arena Elo, text', 'LMArena board', 'LMArena', 'Elo'],
  ['arena_vision', 'Arena Elo, vision', 'LMArena board', 'LMArena', 'Elo'],
  ['ruler', 'RULER', 'Long context', 'NVIDIA', '%'],
  ['needlebench', 'NeedleBench', 'Long context', 'Shanghai AI Lab', '%'],
  ['harmbench', 'HarmBench', '510 behaviors', 'CAIS', '%'],
  ['xstest', 'XSTest', '450 prompts', 'Röttger et al.', '%'],
  ['airbench', 'AIR-Bench 2024', '16 risk categories', 'Zeng et al.', '%'],
  ['prices', 'Provider price pages', 'List prices, USD', 'Each provider', '%'],
];

function makeInitialBenchmarks(): Map<string, Benchmark> {
  const m = new Map<string, Benchmark>();
  for (const [id, name, version, publisher, unit] of DEFAULT_BENCHES) {
    m.set(id, { id, name, version, publisher, verified: null, unit });
  }
  return m;
}

export const LIVE: LiveState = {
  hydrated: false,
  generatedOn: '',
  priceBlend: {
    input_tokens: 40000,
    output_tokens: 4000,
    ratio_label: '10:1 input:output (matches /v1/decide DEFAULT_TASK_TOKENS)',
  },
  compositeFormula: 'Unweighted plain average of admitted category indices.',
  labs: {},
  models: [],
  bySlug: new Map(),
  byId: new Map(),
  benchmarks: makeInitialBenchmarks(),
  scores: new Map(),
  scoresBySlug: new Map(),
  dossiers: new Map(),
  synopses: new Map(),
  editorial: new Map(),
};

function shortName(name: string): string {
  return name.replace(/^Claude\s+/i, '').slice(0, 28);
}

function labMono(lab: string, labName: string): string {
  const known: Record<string, string> = {
    anthropic: 'A',
    openai: 'O',
    google: 'G',
    xai: 'x',
    deepseek: 'D',
    meta: 'M',
    mistral: 'Mi',
    qwen: 'Q',
    cohere: 'C',
    amazon: 'Az',
    nvidia: 'Nv',
  };
  if (known[lab]) return known[lab];
  return (labName || lab).slice(0, 2).toUpperCase() || '?';
}

function fmtUsd(v: number | null): string {
  if (v === null) return 'Not disclosed';
  return v >= 1 ? `$${v.toFixed(2)}` : `$${v.toFixed(3)}`;
}

function fmtTokens(n: number | null): string {
  if (n === null || n <= 0) return 'Not disclosed';
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(n % 1_000_000 === 0 ? 0 : 2)}M tokens`;
  return `${Math.round(n / 1000).toLocaleString()}K tokens`;
}

function buildDossier(rec: LiveModelRecord, generatedOn: string): Dossier {
  const sources: Source[] = [];
  const sourceIndex = new Map<string, number>();
  const addSource = (title: string, url: string): number => {
    if (!url) return 0;
    const existing = sourceIndex.get(url);
    if (existing !== undefined) return existing;
    const n = sources.length + 1;
    sources.push({ n, title: title || url, url });
    sourceIndex.set(url, n);
    return n;
  };

  for (const link of rec.links ?? []) addSource(link.label, link.url);
  const primarySrc = sources.length ? 1 : 0;
  const checked = generatedOn || '';

  const makeCell = (value: string, state: FactState, source = primarySrc, region = 'Model card', date = checked): Cell => ({
    value,
    state: source > 0 ? state : state === 'verified' ? 'unverified' : state,
    source,
    region,
    checked: date,
  });

  const specs: SpecFact[] = [
    {
      id: 'window',
      label: 'Context window',
      ...makeCell(fmtTokens(rec.window), rec.window ? 'verified' : 'not_disclosed', primarySrc, 'Context specification'),
    },
    {
      id: 'output',
      label: 'Max output',
      ...makeCell(fmtTokens(rec.max_output), rec.max_output ? 'verified' : 'not_disclosed', primarySrc, 'Output token limit'),
    },
    {
      id: 'input_mods',
      label: 'Input modalities',
      ...makeCell(
        (rec.input_modalities ?? []).length ? rec.input_modalities.join(', ') : 'Not disclosed',
        (rec.input_modalities ?? []).length ? 'verified' : 'not_disclosed',
        primarySrc,
        'Modalities',
      ),
    },
    {
      id: 'output_mods',
      label: 'Output modalities',
      ...makeCell(
        (rec.output_modalities ?? []).length ? rec.output_modalities.join(', ') : 'Not disclosed',
        (rec.output_modalities ?? []).length ? 'verified' : 'not_disclosed',
        primarySrc,
        'Modalities',
      ),
    },
    {
      id: 'cutoff',
      label: 'Knowledge cutoff',
      ...makeCell(rec.cutoff || 'Not disclosed', rec.cutoff ? 'verified' : 'not_disclosed', primarySrc, 'Training lineage'),
    },
    {
      id: 'weights',
      label: 'Weights & licence',
      ...makeCell(
        `${rec.weights === 'open' ? 'Open weights' : 'Closed weights'}${rec.license_type ? ` (${rec.license_type})` : ''}`,
        primarySrc > 0 ? 'verified' : 'unverified',
        primarySrc,
        'Licensing',
      ),
    },
    {
      id: 'commercial',
      label: 'Commercial use',
      ...makeCell(
        rec.commercial_use && rec.commercial_use !== 'unspecified' ? rec.commercial_use : 'Unverified',
        rec.commercial_use && rec.commercial_use !== 'unspecified' ? 'verified' : 'unverified',
        primarySrc,
        'Commercial terms',
      ),
      wide: true,
    },
  ];

  const offerings: Offering[] = (rec.offerings ?? []).map((o) => {
    const src = addSource(`${o.provider} pricing`, o.source_url || '');
    const d = o.checked || '';
    const batchText =
      o.batch_in !== null && o.batch_out !== null ? `${fmtUsd(o.batch_in)} / ${fmtUsd(o.batch_out)}` : 'Not disclosed';
    return {
      provider: o.provider,
      region: o.region || 'Global',
      input: makeCell(fmtUsd(o.input), o.input !== null ? 'verified' : 'not_disclosed', src, 'Input price', d),
      cached: makeCell(fmtUsd(o.cached), o.cached !== null ? 'verified' : 'not_disclosed', src, 'Cached input', d),
      output: makeCell(fmtUsd(o.output), o.output !== null ? 'verified' : 'not_disclosed', src, 'Output price', d),
      batch: makeCell(batchText, o.batch_in !== null && o.batch_out !== null ? 'verified' : 'not_disclosed', src, 'Batch pricing', d),
      tiers: makeCell('Not disclosed', 'not_disclosed', src, 'Pricing tiers', d),
      eu: makeCell(
        o.eu_resident === true ? 'Yes' : o.eu_resident === false ? 'No' : 'Unverified',
        o.eu_resident !== null ? 'verified' : 'unverified',
        src,
        'EU residency',
        d,
      ),
      retention: makeCell(
        o.retention_days !== null ? `${o.retention_days} days` : 'Not disclosed',
        o.retention_days !== null ? 'verified' : 'not_disclosed',
        src,
        'Data retention',
        d,
      ),
      zeroRetention: makeCell(
        o.zero_retention === true ? 'Yes' : o.zero_retention === false ? 'No' : 'Unverified',
        o.zero_retention !== null ? 'verified' : 'unverified',
        src,
        'Zero retention',
        d,
      ),
    };
  });

  return {
    sources,
    links: rec.links ?? [],
    specs,
    offerings,
  };
}

export function hydrateLiveBundle(bundle: LiveDossierBundle): void {
  LIVE.generatedOn = bundle.generated_on || '';
  if (bundle.price_blend) LIVE.priceBlend = bundle.price_blend;
  if (bundle.composite_formula) LIVE.compositeFormula = bundle.composite_formula;

  const labs: Record<LabId, { name: string; mono: string }> = {};
  const models: Model[] = [];
  const bySlug = new Map<string, Model>();
  const byId = new Map<string, Model>();
  const scores = new Map<string, Measured>();
  const scoresBySlug = new Map<string, Map<string, Measured>>();
  const dossiers = new Map<string, Dossier>();
  const synopses = new Map<string, string>();
  const editorial = new Map<string, Editorial | null>();
  const benchmarks = makeInitialBenchmarks();

  for (const [rawId, b] of Object.entries(bundle.benchmarks || {})) {
    const cid = canonicalBenchId(rawId);
    const existing = benchmarks.get(cid);
    benchmarks.set(cid, {
      id: cid,
      name: b.name || existing?.name || cid,
      version: b.version || existing?.version || '',
      publisher: b.publisher || existing?.publisher || '',
      verified: existing?.verified ?? null,
      unit: b.unit === 'Elo' ? 'Elo' : '%',
    });
  }

  for (const rec of bundle.models || []) {
    if (!labs[rec.lab]) {
      labs[rec.lab] = { name: rec.lab_name || rec.lab, mono: labMono(rec.lab, rec.lab_name) };
    }
    const m: Model = {
      id: rec.id,
      slug: rec.slug,
      name: rec.name,
      short: shortName(rec.name),
      lab: rec.lab,
      labName: rec.lab_name || rec.lab,
      released: rec.released || '',
      price: rec.price ?? { in: 0, out: 0 },
      hasPrice: rec.price !== null,
      weights: rec.weights === 'open' ? 'open' : 'closed',
      window: rec.window ?? 0,
      maxOutput: rec.max_output,
      inputModalities: rec.input_modalities || [],
      outputModalities: rec.output_modalities || [],
      simulated: false,
    };
    models.push(m);
    bySlug.set(m.slug, m);
    byId.set(m.id, m);

    let slugScores = scoresBySlug.get(m.slug);
    if (!slugScores) {
      slugScores = new Map<string, Measured>();
      scoresBySlug.set(m.slug, slugScores);
    }
    for (const [rawBench, s] of Object.entries(rec.scores || {})) {
      const cid = canonicalBenchId(rawBench);
      const key = `${m.slug}|${cid}`;
      if (!scores.has(key) || s.kind === 'verified') {
        const measured: Measured = { state: 'measured', value: s.value, ci: s.ci ?? 0 };
        scores.set(key, measured);
        slugScores.set(cid, measured);
      }
      const b = benchmarks.get(cid);
      if (b && s.verified && (!b.verified || s.verified > b.verified)) {
        b.verified = s.verified;
      }
    }
    scoresBySlug.set(m.slug, slugScores);

    dossiers.set(m.slug, buildDossier(rec, bundle.generated_on));
    synopses.set(m.slug, rec.synopsis || '');

    if (rec.editorial_nuance) {
      const en = rec.editorial_nuance;
      const body: string[] = [];
      if (en.summary) body.push(en.summary);
      if ((en.strengths ?? []).length) body.push(`Strengths: ${en.strengths.join('; ')}.`);
      if ((en.caveats ?? []).length) body.push(`Caveats: ${en.caveats.join('; ')}.`);
      for (const n of en.notes ?? []) body.push(n);
      editorial.set(m.slug, {
        author: en.author || 'ModelSpec editorial',
        date: en.updated_at || '',
        title: `${m.name} editorial note`,
        body,
      });
    } else {
      editorial.set(m.slug, null);
    }
  }

  LIVE.labs = labs;
  LIVE.models = models;
  LIVE.bySlug = bySlug;
  LIVE.byId = byId;
  LIVE.benchmarks = benchmarks;
  LIVE.scores = scores;
  LIVE.scoresBySlug = scoresBySlug;
  LIVE.dossiers = dossiers;
  LIVE.synopses = synopses;
  LIVE.editorial = editorial;
  LIVE.hydrated = true;
}

export async function fetchLiveDossierBundle(url = '/m/dossier-data.json'): Promise<LiveDossierBundle> {
  const res = await fetch(url, { headers: { accept: 'application/json' } });
  if (!res.ok) {
    throw new Error(`Could not load live dossier data (HTTP ${res.status}).`);
  }
  const data = (await res.json()) as LiveDossierBundle;
  if (!data || !Array.isArray(data.models)) {
    throw new Error('Dossier data bundle is malformed.');
  }
  hydrateLiveBundle(data);
  return data;
}

export function resolveLiveModel(routeKey: string): Model | null {
  if (!routeKey) return null;
  const clean = routeKey.replace(/^\/+|\/+$/g, '');
  if (clean.includes('/')) return LIVE.byId.get(clean) ?? null;
  return LIVE.bySlug.get(clean) ?? null;
}

export function dossierPathFor(m: Pick<Model, 'id'>): string {
  return `/m/${m.id}/`;
}
