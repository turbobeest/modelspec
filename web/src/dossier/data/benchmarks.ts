import { LIVE } from './liveStore';
import type { Benchmark, CategoryId } from './types';

export function bench(id: string): Benchmark {
  const found = LIVE.benchmarks.get(id);
  if (found) return found;
  return { id, name: id, version: '', publisher: '', verified: null, unit: '%' };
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
