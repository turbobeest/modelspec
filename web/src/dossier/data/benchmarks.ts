import type { Benchmark, CategoryId } from './types';

const B = (id: string, name: string, version: string, publisher: string, verified: string | null, unit: '%' | 'Elo' = '%'): [string, Benchmark] => [
  id,
  { id, name, version, publisher, verified, unit },
];

export const BENCHMARKS = new Map<string, Benchmark>([
  B('gpqa', 'GPQA Diamond', '198 items, 2023-11', 'Rein et al.', '2026-12-15'),
  B('hle', "Humanity's Last Exam", '2,500 items, 2025-01', 'CAIS and Scale AI', '2026-12-15'),
  B('swe_pro', 'SWE-bench Pro', '2025-09 release', 'Scale AI', '2026-12-14'),
  B('lcb_pro', 'LiveCodeBench Pro', '2025-06 release', 'NYU, Princeton, UCSD, UW', '2026-12-12'),
  B('aime', 'AIME 2026', '30 items, 2026-02', 'MAA', '2026-12-11'),
  B('frontiermath', 'FrontierMath Tiers 1-3', 'v2, 2026-06', 'Epoch AI', '2026-12-16'),
  B('mmlu_pro', 'MMLU-Pro', '12,032 items, 2024-06', 'TIGER Lab', '2026-12-10'),
  B('simpleqa', 'SimpleQA Verified', '1,000 items, 2025-09', 'Google DeepMind', '2026-12-12'),
  B('ifbench', 'IFBench', '300 items, 2025-07', 'Ai2 and UW', '2026-12-13'),
  B('ifeval', 'IFEval', '2023-11 release', 'Google Research', '2026-12-09'),
  B('mmmlu', 'MMMLU', '2024 release', 'OpenAI', '2026-12-10'),
  B('mgsm', 'MGSM', '250 items, 2022-10', 'Google Research', '2026-12-09'),
  B('swe_verified', 'SWE-bench Verified', '500 items, 2024-08', 'OpenAI and Princeton NLP', '2026-12-14'),
  B('terminal', 'Terminal-Bench 4.1', 'v4.1', 'Stanford, Harbor, Laude', '2026-12-16'),
  B('osworld', 'OSWorld', '369 tasks, 2024-04', 'HKU, Salesforce, CMU', '2026-12-13'),
  B('webarena', 'WebArena', '812 tasks, 2023-07', 'CMU', '2026-12-13'),
  B('browsecomp', 'BrowseComp', '1,266 items, 2025-04', 'OpenAI', '2026-12-14'),
  B('mmmu_pro', 'MMMU-Pro', '3,460 items, 2024-09', 'MMMU Team', '2026-12-11'),
  B('mathvista', 'MathVista', '6,141 items, 2023-10', 'UCLA, UW, Microsoft', '2026-12-11'),
  B('chartqa', 'ChartQA', '2022 release', 'Masry et al.', '2026-12-10'),
  B('docvqa', 'DocVQA', '50,000 items, 2020-07', 'CVC and IIIT Hyderabad', '2026-12-10'),
  B('arena_text', 'Arena Elo, text', 'December 2026 board', 'LMArena', '2026-12-16', 'Elo'),
  B('arena_vision', 'Arena Elo, vision', 'December 2026 board', 'LMArena', '2026-12-16', 'Elo'),
  B('ruler', 'RULER', '2024-04 release', 'NVIDIA', '2026-12-12'),
  B('needlebench', 'NeedleBench V2', '2025 release', 'Shanghai AI Laboratory', '2026-12-12'),
  B('harmbench', 'HarmBench', '510 behaviors, 2024-02', 'CAIS', '2026-12-13'),
  B('xstest', 'XSTest', '450 prompts, 2023-08', 'Röttger et al.', '2026-12-13'),
  B('airbench', 'AIR-Bench 2024', '16 risk categories', 'Zeng et al.', '2026-12-13'),
  B('prices', 'Provider price pages', 'List prices, USD', 'Each provider', '2026-12-16'),
  B('probe', 'ModelSpec speed probe', 'Planned, not running', 'ModelSpec', null),
  B('run_review', 'ModelSpec run review', 'Planned, not running', 'ModelSpec', null),
]);

export function bench(id: string): Benchmark {
  const found = BENCHMARKS.get(id);
  if (!found) throw new Error(`Unknown benchmark: ${id}`);
  return found;
}

export const CATEGORIES: { id: CategoryId; label: string; short: string; benches: [string, string] }[] = [
  { id: 'reasoning', label: 'Reasoning', short: 'Reasoning', benches: ['gpqa', 'hle'] },
  { id: 'coding', label: 'Coding', short: 'Coding', benches: ['swe_pro', 'lcb_pro'] },
  { id: 'math', label: 'Math', short: 'Math', benches: ['aime', 'frontiermath'] },
  { id: 'knowledge', label: 'Knowledge', short: 'Knowledge', benches: ['mmlu_pro', 'simpleqa'] },
  { id: 'instruction', label: 'Instruction following', short: 'Instructions', benches: ['ifbench', 'ifeval'] },
  { id: 'multilingual', label: 'Multilingual', short: 'Multilingual', benches: ['mmmlu', 'mgsm'] },
];

export const COMPOSITE_BENCHES = CATEGORIES.flatMap((c) => c.benches);
export const AGENTIC_BENCHES = ['swe_verified', 'terminal', 'osworld', 'webarena', 'browsecomp'];
export const VISION_BENCHES = ['mmmu_pro', 'mathvista', 'chartqa', 'docvqa', 'arena_vision'];
