import type { PlotDef, TabId } from '../plot/def';
import { agenticTable, successCost } from './Agentic';
import { categoryTable } from './CategoryTable';
import { context, correctCost, facets } from './Cost';
import { pareto } from './Pareto';
import { percentiles } from './Percentiles';
import { arena, saturation, trajectory } from './Progress';
import { capabilityRadar, visionRadar } from './Radar';
import { failures, quadrant, taxonomy } from './Safety';
import { winRate } from './WinRate';

export const TABS: { id: TabId; label: string; question: string }[] = [
  { id: 'rank', label: 'Rank & Compare', question: 'Where does it stand, and is the gap real?' },
  { id: 'progress', label: 'Progress Over Time', question: 'How fast is the field moving?' },
  { id: 'cost', label: 'Efficiency & Cost', question: 'What do you get for the money?' },
  { id: 'agentic', label: 'Agentic & Multimodal', question: 'Can it finish real work?' },
  { id: 'safety', label: 'Safety & Diagnostics', question: 'Where does it refuse, and how does it fail?' },
];

export const PLOTS: PlotDef[] = [
  pareto, categoryTable, capabilityRadar, percentiles, winRate,
  trajectory, arena, saturation,
  facets, context, correctCost,
  agenticTable, successCost, visionRadar,
  quadrant, taxonomy, failures,
];

export function plotById(id: string): PlotDef {
  const found = PLOTS.find((p) => p.id === id);
  if (!found) throw new Error(`Unknown plot: ${id}`);
  return found;
}
