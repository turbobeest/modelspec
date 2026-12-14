import type { BoardWeight, Cond, FacetValue, Spec } from "../engine/types";
import type { DecisionSpec } from "../adapter/contract";
import { contractCondition, toDecisionSpec } from "../adapter/view-model";
import type { Axis } from "../state/spec";
import { isCanvasAxisId } from "../components/canvas-axis";
import type { CanvasAxisId } from "../components/canvas-axis";
import { lowerIsBetter } from "../vocabulary";
import type { VocabFacet, VocabRefinement, Vocabulary } from "../vocabulary";
import { z } from "zod";

export type FacetMode = "off" | "must" | "prefer" | "both";
export interface FacetSelection {
  mode: FacetMode;
  op?: "=" | "!=" | "<=" | ">=" | "in" | "not in";
  value?: FacetValue;
  weight?: number;
  weightKey?: string;
  reason?: string;
}
export type BoardSelections = Record<string, FacetSelection>;
declare const sanitizedBoardSelections: unique symbol;
export type SanitizedBoardSelections = BoardSelections & {
  readonly [sanitizedBoardSelections]: true;
};
export const refinementSelectionId = (id: string): string => `refinement.${id}`;
export interface BoardTemplateState {
  selections: BoardSelections;
  mustOrder: string[];
  taskTokens?: { input: number; output: number };
}
export interface Estate { providers: string[]; plans: string[]; hardware: string[] }
export interface BoardUrlState {
  selections: BoardSelections;
  mustOrder: string[];
  estate: Estate;
  canvas?: { x: CanvasAxisId; y: CanvasAxisId };
}
export interface SanitizedBoardState extends Omit<BoardUrlState, "selections"> {
  selections: SanitizedBoardSelections;
  notes: string[];
}
export interface LegacyBoardState extends SanitizedBoardState {}

const UNRANKED_OBJECTIVE = { "-offering.cost_per_task": 1 };

const facetValueSchema = z.union([
  z.string(), z.number().finite(), z.boolean(), z.array(z.string()),
  z.object({ best: z.number().finite().nonnegative() }).strict(),
]);
const selectionSchema = z.object({
  mode: z.enum(["off", "must", "prefer", "both"]),
  op: z.enum(["=", "!=", "<=", ">=", "in", "not in"]).optional(),
  value: facetValueSchema.optional(),
  weight: z.number().finite().nonnegative().max(1).optional(),
  weightKey: z.string().optional(),
  reason: z.string().optional(),
});
const boardUrlSchema = z.object({
  selections: z.record(z.string(), selectionSchema).default({}),
  mustOrder: z.array(z.string()).default([]),
  estate: z.object({
    providers: z.array(z.string()), plans: z.array(z.string()), hardware: z.array(z.string()),
  }),
  canvas: z.object({
    x: z.string().refine(isCanvasAxisId),
    y: z.string().refine(isCanvasAxisId),
  }).optional(),
});

const GROUPS: Readonly<Record<string, string>> = {
  "model.class": "What it does",
  "model.input_modalities": "What it does",
  "model.output_modalities": "What it does",
  "offering.cost_per_task": "Budget",
  "offering.price.input": "Budget",
  "offering.price.output": "Budget",
  "offering.price.cached_input": "Budget",
  "offering.price.batch_input": "Budget",
  "offering.price.batch_output": "Budget",
  "model.context_window": "Size of work",
  "model.max_output_tokens": "Size of work",
  "offering.provider": "Where it runs",
  "offering.region": "Where it runs",
  "offering.eu_resident": "Where it runs",
  "offering.private_deployment": "Where it runs",
  "model.fits_hardware": "Where it runs",
  "offering.data.trains_on_customer_data": "Your data",
  "offering.data.retention": "Your data",
  "offering.data.zero_retention": "Your data",
  "offering.attestation.baa": "Your data",
  "offering.attestation.soc2": "Your data",
  "model.weights_openness": "Licence",
  "licence.commercial_use": "Licence",
  "licence.user_cap": "Licence",
  "licence.output_training": "Licence",
  "licence.fine_tuning": "Licence",
  "feature.tool_calling": "Features",
  "feature.structured_output": "Features",
  "feature.streaming": "Features",
  "feature.effort_controls": "Features",
  "feature.batch": "Features",
  "origin.lab_jurisdiction": "Provenance",
  "model.lifecycle": "Provenance",
  "model.release_date": "Provenance",
  "offering.speed.time_to_first_token": "Speed",
  "offering.speed.throughput": "Speed",
};

export const GROUP_ORDER = [
  "What it does", "What it's good at", "Budget", "Size of work", "Where it runs",
  "Your data", "Licence", "Features", "Provenance", "Speed", "Other",
] as const;

export const facetGroup = (id: string): string =>
  id.startsWith("capability.") ? "What it's good at" : (GROUPS[id] ?? "Other");

export const supportsPreference = (facet: VocabFacet): boolean => facet.preference !== null;

export function defaultFacetValue(facet: VocabFacet): FacetValue | undefined {
  if (facet.value_type === "boolean") return true;
  if (facet.value_type === "number") {
    if (typeof facet.range?.min !== "number" || typeof facet.range?.max !== "number") return undefined;
    const { min, max } = facet.range;
    return min + (max - min) / 2;
  }
  const first = facet.values?.find((item) => item.has_data !== false)?.value ?? facet.literals?.[0] ?? "";
  return facet.value_type === "set" ? [String(first)] : first;
}

export function defaultFacetOp(facet: VocabFacet): FacetSelection["op"] {
  if (facet.value_type === "number" || facet.value_type === "date") {
    return lowerIsBetter(facet) && facet.operators.includes("<=") ? "<=" : ">=";
  }
  return facet.value_type === "set" && facet.operators.includes("in") ? "in" : "=";
}

export function nextMustOrder(
  mustOrder: readonly string[],
  selections: BoardSelections,
  facetId: string,
  next: FacetSelection,
): string[] {
  const currentMusts = Object.entries(selections)
    .filter(([, choice]) => choice.mode === "must" || choice.mode === "both")
    .map(([id], index) => ({ id, index }))
    .sort((left, right) => {
      const groupRank = (id: string) => GROUP_ORDER.findIndex((group) => group === facetGroup(id));
      const groupDifference = groupRank(left.id) - groupRank(right.id);
      return groupDifference || left.index - right.index;
    })
    .map(({ id }) => id);
  const currentMustSet = new Set(currentMusts);
  const storedCurrentMusts = [...new Set(mustOrder.filter((id) => currentMustSet.has(id)))];
  const reconciled = storedCurrentMusts.length === currentMusts.length
    ? storedCurrentMusts
    : currentMusts;
  const wasMust = selections[facetId]?.mode === "must" || selections[facetId]?.mode === "both";
  const isMust = next.mode === "must" || next.mode === "both";
  if (isMust && !wasMust) return [...reconciled, facetId];
  if (!isMust && wasMust) return reconciled.filter((id) => id !== facetId);
  return reconciled;
}

function conditionFor(facet: VocabFacet, choice: FacetSelection): Cond | null {
  if (choice.value === undefined && !["number", "date"].includes(facet.value_type)) return null;
  if (Array.isArray(choice.value) && choice.value.length === 0) return null;
  const value = choice.value ?? defaultFacetValue(facet);
  if (value === undefined) return null;
  return {
    f: "facet",
    facet: facet.id.replace(/^capability\./, ""),
    op: choice.op ?? defaultFacetOp(facet) ?? "=",
    value,
  };
}

const BOARD_CONDITION = /^(\S+) (not in|in|!=|<=|>=|=) (.+)$/;

function parseConditionValue(text: string): FacetValue {
  const best = /^best\((.+)\)$/.exec(text);
  if (best) return { best: Number(best[1]) };
  if (text.startsWith("{") && text.endsWith("}")) {
    const body = text.slice(1, -1);
    return body ? body.split(", ").map(parseScalarValue).map(String) : [];
  }
  return parseScalarValue(text);
}

function parseScalarValue(text: string): string | number | boolean {
  if (text === "true") return true;
  if (text === "false") return false;
  if (/^-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(text)) return Number(text);
  if (text.startsWith('"') && text.endsWith('"')) {
    const parsed: unknown = JSON.parse(text);
    if (typeof parsed === "string") return parsed;
  }
  return text;
}

/** Parse the compact condition form that the board sends to the decision API. */
export function parseBoardCondition(condition: string): { facetId: string; op: NonNullable<FacetSelection["op"]>; value: FacetValue } {
  const match = BOARD_CONDITION.exec(condition);
  if (!match) throw new Error(`Template condition is not editable on the facet board: ${condition}`);
  const [, facetId, op, text] = match;
  return {
    facetId,
    op: z.enum(["=", "!=", "<=", ">=", "in", "not in"]).parse(op),
    value: parseConditionValue(text),
  };
}

/** Format a board condition with the same compact-value rules as API serialization. */
export function formatBoardCondition(facetId: string, choice: FacetSelection): string {
  return contractCondition({
    f: "facet",
    facet: facetId,
    op: choice.op ?? "=",
    value: choice.value ?? "",
  });
}

/** Convert one canonical vocabulary template into board selections and token counts. */
export function templateToBoard(
  template: NonNullable<Vocabulary["templates"]>[number],
  vocabulary: Vocabulary,
): BoardTemplateState {
  const selections: BoardSelections = {};
  const mustOrder: string[] = [];
  const addReason = (facetId: string, reason: string) => {
    const current = selections[facetId]?.reason;
    return current && current !== reason ? `${current} ${reason}` : reason;
  };
  // The board shows a domain as its capability row; the contract names the domain.
  const boardId = (id: string) =>
    template.needs.domains.includes(id) || vocabulary.domains.some((domain) => domain.id === id)
      ? `capability.${id}` : id;
  for (const row of template.where) {
    const parsed = parseBoardCondition(row.condition);
    const facetId = boardId(parsed.facetId);
    if (!mustOrder.includes(facetId)) mustOrder.push(facetId);
    const current = selections[facetId];
    selections[facetId] = {
      ...current,
      mode: current?.mode === "prefer" ? "both" : "must",
      op: parsed.op,
      value: parsed.value,
      reason: addReason(facetId, row.reason),
    };
  }
  for (const [weightKey, preference] of Object.entries(template.weights)) {
    const objective = weightKey.startsWith("-") ? weightKey.slice(1) : weightKey;
    const facetId = boardId(objective);
    const current = selections[facetId];
    selections[facetId] = {
      ...current,
      mode: current?.mode === "must" ? "both" : "prefer",
      weight: preference.weight,
      weightKey,
      reason: addReason(facetId, preference.reason),
    };
  }
  return { selections, mustOrder, ...(template.task_tokens ? { taskTokens: template.task_tokens } : {}) };
}

/** Convert the visible board literally: gates become where conditions; weights rank only. */
export function boardToSpec(
  base: Spec,
  vocabulary: Vocabulary,
  selections: SanitizedBoardSelections,
  mustOrder: readonly string[] = Object.keys(selections),
): Spec {
  const grouped = groupFacets(vocabulary);
  const synthetic = [...grouped.groups.flatMap((group) => group.facets), ...grouped.untracked];
  const facetsById = new Map(synthetic.map((facet) => [facet.id, facet]));
  const boardIds = new Set(facetsById.keys());
  const preserved = base.conds.filter((condition) => condition.f !== "facet" || !boardIds.has(condition.facet));
  const orderedIds = [...new Set([
    ...mustOrder,
    ...Object.keys(selections).filter((id) => !mustOrder.includes(id)),
  ])];
  const gates = orderedIds.flatMap((id) => {
    const facet = facetsById.get(id);
    const choice = selections[id];
    if (!choice || (choice.mode !== "must" && choice.mode !== "both") || !facet) return [];
    const condition = conditionFor(facet, choice);
    return condition ? [condition] : [];
  });
  const selectedWeights = allocateBoardWeights(vocabulary, selections).weights;
  const selectedDomain = Object.keys(selections).find((id) =>
    id.startsWith("capability.") && selections[id].mode !== "off",
  )?.slice("capability.".length);
  const domain = selectedDomain ? vocabulary.domains.find((item) => item.id === selectedDomain) : undefined;
  const currentDomain = vocabulary.domains.find((item) => item.id === base.domain);
  return {
    ...base,
    task: "",
    conds: [...preserved, ...gates],
    boardWeights: selectedWeights,
    ...(domain ? {
      domain: domain.id,
      basis: "estimate" as const,
      bench: domain.default_benchmark ?? domain.benchmarks[0] ?? base.bench,
    } : { domain: currentDomain?.id, basis: base.basis }),
  };
}

/** Admit board state into the app only when every active control is editable now. */
export function sanitizeBoardState(
  state: BoardUrlState,
  vocabulary: Vocabulary,
  priorNotes: readonly string[] = [],
): SanitizedBoardState {
  const editableFacets = new Set(
    vocabulary.facets.filter((facet) => facet.has_data !== false && facet.known !== 0).map((facet) => facet.id),
  );
  const editableDomains = new Set(
    vocabulary.domains.filter((domain) => domain.estimate_models !== 0)
      .map((domain) => `capability.${domain.id}`),
  );
  const editableRefinements = new Set(
    (vocabulary.refinements ?? [])
      .filter((row) => row.evidence_state === "live" || row.evidence_state === "thin")
      .map((row) => refinementSelectionId(row.id)),
  );
  const editable = new Set([...editableFacets, ...editableDomains, ...editableRefinements]);
  const labels = new Map<string, string>([
    ...vocabulary.facets.map((facet) => [facet.id, facet.label] as const),
    ...vocabulary.domains.map((domain) => [`capability.${domain.id}`, domain.name] as const),
    ...(vocabulary.refinements ?? []).map((row) => [refinementSelectionId(row.id), row.name] as const),
  ]);
  const selections: BoardSelections = {};
  const notes = [...priorNotes];
  const fallbackLabel = (id: string): string => {
    const [namespace, ...parts] = id.split(".");
    const readable = parts.join(" ").replaceAll("_", " ").trim();
    if (namespace === "capability") return readable ? `${readable} capability` : "old capability setting";
    if (namespace === "refinement") return readable ? `${readable} refinement` : "old refinement setting";
    return "old decision setting";
  };
  for (const [id, choice] of Object.entries(state.selections)) {
    if (choice.mode === "off") continue;
    if (!editable.has(id)) {
      notes.push(`${labels.get(id) ?? fallbackLabel(id)} is not editable in this snapshot, so it is not applied.`);
      continue;
    }
    const weightKey = id.startsWith("refinement.")
      ? vocabulary.refinements?.find((row) => refinementSelectionId(row.id) === id)?.weight_key
      : preferenceKey(id, vocabulary.facets.find((facet) => facet.id === id));
    if (choice.weightKey !== undefined && weightKey !== undefined && choice.weightKey !== weightKey) {
      selections[id] = { ...choice, weightKey };
      notes.push(`${labels.get(id) ?? fallbackLabel(id)} preference now uses the dimension and direction shown by this board.`);
    } else selections[id] = choice;
  }
  const activeMusts = new Set(Object.entries(selections).flatMap(([id, choice]) =>
    choice.mode === "must" || choice.mode === "both" ? [id] : [],
  ));
  // A held id the snapshot no longer lists (a plan split or withdrawn since the
  // estate was saved) is dropped: the engine refuses an id outside its vocabulary.
  // A kind the vocabulary lists nothing for (an older vocabulary) is kept as is:
  // it cannot say an id is gone, and dropping it would lose the saved estate.
  const listed = {
    providers: new Set(vocabulary.estate.providers),
    plans: new Set(vocabulary.estate.plans.map((plan) => plan.id)),
    hardware: new Set(vocabulary.estate.devices),
  };
  const kept = (kind: keyof typeof listed, id: string) =>
    listed[kind].size === 0 || listed[kind].has(id);
  const estate = {
    providers: state.estate.providers.filter((id) => kept("providers", id)),
    plans: state.estate.plans.filter((id) => kept("plans", id)),
    hardware: state.estate.hardware.filter((id) => kept("hardware", id)),
  };
  for (const kind of ["providers", "plans", "hardware"] as const) {
    for (const id of state.estate[kind]) {
      if (!kept(kind, id)) notes.push(`${id} is not in this snapshot, so it is not used.`);
    }
  }
  return {
    selections: selections as SanitizedBoardSelections,
    mustOrder: [...new Set(state.mustOrder.filter((id) => activeMusts.has(id)))],
    estate,
    ...(state.canvas ? { canvas: state.canvas } : {}),
    notes: [...new Set(notes)],
  };
}

function preferenceKey(facetId: string, facet?: VocabFacet): string {
  if (facetId.startsWith("capability.")) return facetId.slice("capability.".length);
  return facet?.preference?.kind === "continuous" && lowerIsBetter(facet) ? `-${facetId}` : facetId;
}

export function boardWeights(
  vocabulary: Vocabulary,
  selections: BoardSelections,
): Record<string, BoardWeight> {
  return allocateBoardWeights(vocabulary, selections).weights;
}

export interface RefinementAllocation {
  weight: number;
  max: number;
}

export interface BoardAllocation {
  selections: BoardSelections;
  weights: Record<string, BoardWeight>;
  refinements: Record<string, RefinementAllocation>;
  general: Record<string, number>;
}

const stableWeight = (weight: number): number => Math.round(weight * 1e12) / 1e12;

/** Resolve every refinement share once for state, controls, display and requests. */
export function allocateBoardWeights(
  vocabulary: Pick<Vocabulary, "refinements"> & { facets?: VocabFacet[] },
  selections: BoardSelections,
): BoardAllocation {
  const normalized = { ...selections };
  const entries = Object.entries(selections).flatMap<[string, BoardWeight]>(([facetId, choice]) => {
    if (facetId.startsWith("refinement.")) return [];
    const row = vocabulary.facets?.find((facet) => facet.id === facetId);
    const preference = facetId.startsWith("capability.")
      ? { kind: "continuous" as const }
      : row?.preference;
    if (
      (choice.mode !== "prefer" && choice.mode !== "both") ||
      preference === null || preference === undefined
    ) return [];
    // A leading `-` is how the engine minimises an objective (MODEL-297).
    const id = preferenceKey(facetId, row);
    const weight = choice.weight ?? 0.5;
    if (preference.kind === "value") {
      const preferred = choice.value;
      if (typeof preferred !== "string" && typeof preferred !== "boolean") return [];
      return [[id, { prefer: preferred, weight }]];
    }
    return [[id, weight]];
  });
  const weights: Record<string, BoardWeight> = Object.fromEntries(entries);
  const allocations: Record<string, RefinementAllocation> = {};
  const general: Record<string, number> = {};
  const refinementsByParent = new Map<string, VocabRefinement[]>();
  for (const refinement of vocabulary.refinements ?? []) {
    const siblings = refinementsByParent.get(refinement.parent_domain) ?? [];
    siblings.push(refinement);
    refinementsByParent.set(refinement.parent_domain, siblings);
  }
  for (const [parentDomain, refinements] of refinementsByParent) {
    const parentChoice = selections[`capability.${parentDomain}`];
    const parentActive = parentChoice?.mode === "must" || parentChoice?.mode === "prefer" || parentChoice?.mode === "both";
    if (!parentActive) continue;
    const active = refinements.filter((refinement) =>
      selections[refinementSelectionId(refinement.id)]?.mode === "prefer",
    );
    const parentRanks = parentChoice?.mode === "prefer" || parentChoice?.mode === "both";
    const parentWeight = parentRanks ? parentChoice.weight ?? 0.5 : null;
    const requested = active.map((refinement) => ({
      refinement,
      selectionId: refinementSelectionId(refinement.id),
      weight: selections[refinementSelectionId(refinement.id)]?.weight ??
        (parentWeight === null ? 0.5 : parentWeight / 2),
    }));
    const requestedTotal = requested.reduce((sum, item) => sum + item.weight, 0);
    const scale = parentWeight !== null && requestedTotal > parentWeight
      ? parentWeight / requestedTotal
      : 1;
    const resolved = requested.map((item) => ({ ...item, weight: stableWeight(item.weight * scale) }));
    const resolvedTotal = resolved.reduce((sum, item) => sum + item.weight, 0);
    if (parentWeight !== null) {
      general[parentDomain] = stableWeight(Math.max(0, parentWeight - resolvedTotal));
      weights[parentDomain] = general[parentDomain];
    }
    for (const item of resolved) {
      normalized[item.selectionId] = {
        ...selections[item.selectionId],
        mode: "prefer",
        weight: item.weight,
      };
      allocations[item.selectionId] = {
        weight: item.weight,
        max: parentWeight === null
          ? 1
          : Math.max(0, parentWeight - (resolvedTotal - item.weight)),
      };
      weights[item.refinement.weight_key] = item.weight;
    }
  }
  return { selections: normalized, weights, refinements: allocations, general };
}

export function refinementWeightKeys(vocabulary: Vocabulary): Set<string> {
  return new Set((vocabulary.refinements ?? []).map((row) => row.weight_key));
}

/** Remove refinement objectives for the pre-MODEL-190 engine and restore their parent share. */
export function foldRefinementWeights(spec: Spec, vocabulary: Vocabulary): Spec {
  if (!spec.boardWeights) return spec;
  const refinementsByKey = new Map(
    (vocabulary.refinements ?? []).map((row) => [row.weight_key, row]),
  );
  const weights: Record<string, BoardWeight> = {};
  for (const [key, weight] of Object.entries(spec.boardWeights)) {
    const refinement = refinementsByKey.get(key);
    if (!refinement) weights[key] = weight;
    else {
      const parent = weights[refinement.parent_domain];
      if (typeof weight !== "number" || (parent !== undefined && typeof parent !== "number")) {
        throw new Error(`Refinement ${key} must have a continuous weight.`);
      }
      weights[refinement.parent_domain] = (parent ?? 0) + weight;
    }
  }
  return { ...spec, boardWeights: weights };
}

export function toBoardDecisionSpec(spec: Spec, explain: "none" | "summary" | "full"): DecisionSpec {
  const contract = toDecisionSpec(spec, explain);
  const positiveWeights = Object.fromEntries(
    Object.entries(spec.boardWeights ?? {}).filter(([, term]) =>
      typeof term === "number" ? term > 0 : term.weight > 0,
    ),
  );
  return spec.boardWeights !== undefined
    ? { ...contract, optimize: { weights: Object.keys(positiveWeights).length > 0 ? positiveWeights : UNRANKED_OBJECTIVE } }
    : contract;
}

export function boardHasPreference(spec: Spec): boolean {
  return spec.boardWeights !== undefined && Object.values(spec.boardWeights).some((term) =>
    typeof term === "number" ? term > 0 : term.weight > 0,
  );
}

export function encodeBoardSpec(spec: Spec, axis: Axis, board: BoardUrlState): string {
  const productionSpec = { ...spec };
  delete productionSpec.boardWeights;
  return "#s=" + btoa(encodeURIComponent(JSON.stringify({ ...productionSpec, x: axis, board })));
}

export function decodeBoardState(hash: string): BoardUrlState | null {
  try {
    const raw: unknown = JSON.parse(decodeURIComponent(atob(hash.replace(/^#s=/, ""))));
    return z.object({ board: boardUrlSchema }).parse(raw).board;
  } catch {
    return null;
  }
}

const LEGACY_CLASS: Readonly<Record<string, string>> = {
  llm: "text-generator",
  embed: "vectoriser",
  rerank: "orderer",
  vision: "analyser",
  speech: "transcriber",
  decision: "decider",
};

function legacyConditionSelection(condition: Cond): { facetId: string; selection: FacetSelection } | null {
  if (condition.soft) return null;
  switch (condition.f) {
    case "type":
      return { facetId: "model.class", selection: { mode: "must", op: "=", value: LEGACY_CLASS[condition.v] } };
    case "active":
      return { facetId: "model.lifecycle", selection: { mode: "must", op: "=", value: "active" } };
    case "ctx":
      return { facetId: "model.context_window", selection: { mode: "must", op: ">=", value: condition.min } };
    case "open":
      return { facetId: "model.weights_openness", selection: { mode: "must", op: condition.v ? "=" : "!=", value: "open_weights" } };
    case "commercial":
      return { facetId: "licence.commercial_use", selection: { mode: "must", op: "in", value: ["permitted", "permitted_with_conditions"] } };
    case "task$":
      return { facetId: "offering.cost_per_task", selection: { mode: "must", op: "<=", value: condition.max } };
    case "in$":
      return { facetId: "offering.price.input", selection: { mode: "must", op: "<=", value: condition.max } };
    case "resid":
      return { facetId: "offering.region", selection: { mode: "must", op: "in", value: [condition.v] } };
    case "ret0":
      return { facetId: "offering.data.zero_retention", selection: { mode: "must", op: "=", value: true } };
    case "ttft":
      return { facetId: "offering.speed.time_to_first_token", selection: { mode: "must", op: "<=", value: condition.max } };
    case "tps":
      return { facetId: "offering.speed.throughput", selection: { mode: "must", op: ">=", value: condition.min } };
    case "origin":
      return { facetId: "origin.lab_jurisdiction", selection: { mode: "must", op: "not in", value: condition.ex } };
    case "facet":
      return { facetId: condition.facet, selection: { mode: "must", op: condition.op, value: condition.value } };
    case "bench":
    case "rel":
      return null;
  }
}

/** Restore saved requirements through the same editable controls as the board. */
export function restoreBoardState(spec: Spec, board: BoardUrlState, vocabulary: Vocabulary): SanitizedBoardState {
  const owned = new Set(Object.keys(board.selections).flatMap((id) => [id, id.replace(/^capability\./, "")]));
  const remaining = spec.conds.filter((condition) => {
    const mapped = legacyConditionSelection(condition);
    return !owned.has(condition.f === "facet" ? condition.facet : mapped?.facetId ?? "");
  }).map((condition) => condition.f === "facet" && vocabulary.domains.some((domain) => domain.id === condition.facet)
    ? { ...condition, facet: `capability.${condition.facet}` }
    : condition);
  const compatible = legacySpecToBoard(
    { ...spec, conds: remaining, task: "", bar: undefined, w: { cap: 0, cost: 0, speed: 0 } },
    vocabulary,
    board.estate,
  );
  const notes = compatible.mustOrder.length
    ? [...compatible.notes, "Additional saved requirements are shown as Must controls."]
    : compatible.notes;
  const previousByFacet = new Map<string, Cond>();
  for (const condition of remaining) {
    const mapped = legacyConditionSelection(condition);
    if (!mapped) continue;
    const previous = previousByFacet.get(mapped.facetId);
    if (previous)
      notes.push(`Your saved link also asked for ${contractCondition(previous)}; the board keeps only the last requirement for this facet, so that earlier condition is not applied.`);
    previousByFacet.set(mapped.facetId, condition);
  }
  return sanitizeBoardState({
    ...board,
    selections: { ...compatible.selections, ...board.selections },
    mustOrder: [...compatible.mustOrder, ...board.mustOrder],
  }, vocabulary, notes);
}

/** Translate a permalink written by the retired composer into visible board state. */
export function legacySpecToBoard(spec: Spec, vocabulary: Vocabulary, estate: Estate): LegacyBoardState {
  const knownFacets = new Set([
    ...vocabulary.facets.map((facet) => facet.id),
    ...vocabulary.domains.map((domain) => `capability.${domain.id}`),
  ]);
  const editableFacets = new Set([
    ...vocabulary.facets.filter((facet) => facet.has_data !== false && facet.known !== 0).map((facet) => facet.id),
    ...vocabulary.domains.filter((domain) => domain.estimate_models !== 0).map((domain) => `capability.${domain.id}`),
  ]);
  const facetLabels = new Map([
    ...vocabulary.facets.map((facet) => [facet.id, facet.label] as const),
    ...vocabulary.domains.map((domain) => [`capability.${domain.id}`, domain.name] as const),
  ]);
  const selections: BoardSelections = {};
  const mustOrder: string[] = [];
  const notes: string[] = [];
  for (const condition of spec.conds) {
    const mapped = legacyConditionSelection(condition);
    if (mapped && editableFacets.has(mapped.facetId)) {
      selections[mapped.facetId] = mapped.selection;
      mustOrder.push(mapped.facetId);
      continue;
    }
    if (mapped && knownFacets.has(mapped.facetId)) {
      notes.push(`Your old link also selected ${facetLabels.get(mapped.facetId) ?? mapped.facetId}; the board doesn't track it in this snapshot, so it's not applied.`);
      continue;
    }
    if (condition.soft)
      notes.push(`Your old link also asked for ${contractCondition(condition)}; the board can't express that, so it's not applied.`);
    else if (condition.f === "bench")
      notes.push(`Your old link also asked for ${contractCondition(condition)}; the board can't express that single-benchmark floor, so it's not applied.`);
    else if (condition.f === "rel")
      notes.push(`Your old link also asked for ${contractCondition(condition)}; the board can't express that relative-model condition, so it's not applied.`);
    else
      notes.push(`Your old link also asked for ${contractCondition(condition)}; the board can't express that condition, so it's not applied.`);
  }
  const addPreference = (facetId: string, weightKey: string, weight: number) => {
    if (weight <= 0 || !knownFacets.has(facetId)) return false;
    if (!editableFacets.has(facetId)) {
      notes.push(`Your old link also ranked on ${facetLabels.get(facetId) ?? facetId}; the board doesn't track it in this snapshot, so it's not applied.`);
      return false;
    }
    const current = selections[facetId];
    selections[facetId] = {
      ...current,
      mode: current?.mode === "must" ? "both" : "prefer",
      weight,
      weightKey,
    };
    return true;
  };
  if (spec.w.cap > 0) {
    const facetId = spec.domain ? `capability.${spec.domain}` : null;
    if (!facetId || !knownFacets.has(facetId))
      notes.push(`Your old link also ranked on ${spec.bench}; the board can't express that without a capability domain, so it's not applied.`);
    else {
      const added = addPreference(facetId, spec.domain ?? spec.bench, spec.w.cap);
      if (added && spec.basis === "benchmark")
        notes.push(`Your old link ranked on ${spec.bench}; the board applies the visible ${spec.domain?.replaceAll("_", " ")} capability estimate instead.`);
    }
  }
  addPreference("offering.cost_per_task", "-offering.cost_per_task", spec.w.cost);
  if (!addPreference("offering.speed.throughput", "offering.speed.throughput", spec.w.speed) && spec.w.speed > 0)
    notes.push("Your old link also preferred throughput; the board can't express that on this snapshot, so it's not applied.");
  if (spec.task?.trim())
    notes.push("The old task description remains in this link for provenance. The board does not interpret free text.");
  if (spec.bar !== undefined)
    notes.push("Your old link also set a shortlist threshold; the board can't express that, so it's not applied.");
  return sanitizeBoardState(
    { selections, mustOrder: [...new Set(mustOrder)], estate },
    vocabulary,
    notes,
  );
}

/** Keep only legacy values that the board either displays or needs to reconstruct visible controls. */
export function legacyBoardBaseSpec(spec: Spec): Spec {
  return { ...spec, task: "", conds: [], bar: undefined };
}

export const hasEstate = (estate: Estate): boolean =>
  estate.providers.length + estate.plans.length + estate.hardware.length > 0;

/** The spec's `estate` block: what the caller holds, sent for one decision and never stored. */
export function estatePayload(estate: Estate): NonNullable<DecisionSpec["estate"]> {
  return {
    ...(estate.providers.length ? { providers: [...estate.providers] } : {}),
    ...(estate.plans.length ? { plans: [...estate.plans] } : {}),
    ...(estate.hardware.length ? { devices: [...estate.hardware] } : {}),
  };
}

export function groupFacets(vocabulary: Vocabulary) {
  const capabilityFacets: VocabFacet[] = vocabulary.domains.map((domain) => ({
    id: `capability.${domain.id}`,
    label: domain.name,
    definition: `Capability estimate from ${domain.estimate_benchmarks?.length ?? domain.benchmarks.length} benchmarks.`,
    subject: "model",
    value_type: "number",
    unit: null,
    operators: [">=", "<=", "="],
    objective: true,
    risk: "capability",
    computed_by: "capability_estimate",
    known: domain.estimate_models,
    of: vocabulary.coverage?.models ?? Math.max(...vocabulary.facets.filter((facet) => facet.subject === "model").map((facet) => facet.of ?? 0), 0),
    range: { min: 0, max: 1 },
    preference: {
      kind: "continuous",
      directions: ["max", "min"],
      threshold: "where",
    },
  }));
  // A vocabulary fact that applies to no model in the lineup (`of` is 0) is on no list (MODEL-649). The capability facets keep theirs: their `of` is 0 when no count is published.
  const all = [...capabilityFacets, ...vocabulary.facets.filter((facet) => facet.of !== 0)];
  const tracked = all.filter((facet) => facet.has_data !== false && facet.known !== 0);
  const groups = GROUP_ORDER.map((name) => ({
    name,
    facets: tracked.filter((facet) => facetGroup(facet.id) === name),
  })).filter((group) => group.facets.length);
  return { groups, untracked: all.filter((facet) => facet.has_data === false || facet.known === 0) };
}

export function readEstate(): Estate {
  try {
    const value = JSON.parse(localStorage.getItem("modelspec-estate-v1") ?? "null") as Partial<Estate> | null;
    return { providers: value?.providers ?? [], plans: value?.plans ?? [], hardware: value?.hardware ?? [] };
  } catch { return { providers: [], plans: [], hardware: [] }; }
}

export function writeEstate(estate: Estate): void {
  try { localStorage.setItem("modelspec-estate-v1", JSON.stringify(estate)); } catch { /* storage is optional */ }
}
