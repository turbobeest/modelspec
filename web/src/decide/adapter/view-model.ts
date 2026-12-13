import type {
  BenchDef,
  BestValue,
  Cond,
  Evidence,
  FacetValue,
  Model,
  Offering,
  Spec,
  TypeKey,
} from "../engine/types";
import type { FullEval, FunnelStep, NearMiss, Question, RankedRow, Row, Test } from "../engine/reference";
import type { Axis } from "../state/spec";
import { usesDomainEstimate } from "../engine/types";
import type { AdapterDecision } from "./index";
import type {
  Decision,
  DecisionSpec,
  EvidenceItem,
  OfferingRef,
} from "./contract";
import { notApplicableLine } from "./not-applicable";
import {
  conditionWithoutSentence,
  facetName,
  isObjectiveCondition,
  renderContractCondition,
  renderUnknownFacets,
  valueLabel,
  valueWithUnit,
} from "./condition-label";

const CLASS_TO_TYPE: Readonly<Record<string, TypeKey>> = {
  "text-generator": "llm",
  vectoriser: "embed",
  orderer: "rerank",
  transcriber: "speech",
  analyser: "vision",
  decider: "decision",
};

const ALL_TYPES: TypeKey[] = [
  "llm",
  "embed",
  "rerank",
  "vision",
  "speech",
  "decision",
];

const TYPE_BY_CLASS = new Map(
  Object.entries(CLASS_TO_TYPE).map(([modelClass, type]) => [modelClass, type]),
);

/** Model classes constrained by the same conditions sent to the decision engine. */
export function selectedModelTypes(spec: Spec): ReadonlySet<TypeKey> | null {
  let selected = new Set<TypeKey>(ALL_TYPES);
  let constrained = false;
  for (const condition of spec.conds) {
    if (condition.f === "type") {
      constrained = true;
      selected = new Set([...selected].filter((type) => type === condition.v));
      continue;
    }
    if (condition.f !== "facet" || condition.facet !== "model.class") continue;
    constrained = true;
    const values = Array.isArray(condition.value) ? condition.value : [condition.value];
    const types = new Set(values.flatMap((value) => {
      const type = typeof value === "string" ? TYPE_BY_CLASS.get(value) : undefined;
      return type ? [type] : [];
    }));
    selected = new Set([...selected].filter((type) =>
      condition.op === "!=" || condition.op === "not in"
        ? !types.has(type)
        : types.has(type),
    ));
  }
  return constrained ? selected : null;
}

const slug = (value: string) =>
  value
    .toLowerCase()
    .replaceAll(/[^a-z0-9]+/g, "_")
    .replaceAll(/^_+|_+$/g, "");

/** Display and lab names by model ID, from the published vocabulary. */
export type ModelNames = Readonly<
  Record<string, { display_name: string | null; lab?: string; lab_name?: string | null; class?: string | null }>
>;
interface Names {
  models: ModelNames;
  providers: Readonly<Record<string, string>>;
}

function classId(type: Extract<Cond, { f: "type" }>["v"]): string {
  switch (type) {
    case "llm":
      return "text-generator";
    case "embed":
      return "vectoriser";
    case "rerank":
      return "orderer";
    case "vision":
      return "analyser";
    case "speech":
      return "transcriber";
    case "decision":
      return "decider";
  }
}

const BARE = /^[A-Za-z0-9_][A-Za-z0-9_.:/+@-]*$/;
const RESERVED = new Set(["in", "not", "measured_after", "soft", "unknown", "true", "false"]);

export const isBestValue = (value: unknown): value is BestValue =>
  typeof value === "object" && value !== null && !Array.isArray(value) && "best" in value;

/** A margin as the engine renders it: always with a decimal point, as in `best(1.0)`. */
export const bestMargin = (value: number): string =>
  Number.isInteger(value) ? value.toFixed(1) : String(value);

/** A value in the compact condition syntax: bare when it would read back as itself. */
export function compactValue(value: FacetValue): string {
  if (isBestValue(value)) return `best(${bestMargin(value.best)})`;
  if (Array.isArray(value)) return `{${value.map(compactValue).join(", ")}}`;
  if (typeof value === "boolean" || typeof value === "number") return JSON.stringify(value);
  const looksTyped = /^-?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$/.test(value);
  return BARE.test(value) && !looksTyped && !RESERVED.has(value) && !value.endsWith(":")
    ? value
    : JSON.stringify(value);
}

export function contractCondition(condition: Cond): string {
  const soft = condition.soft ? " soft(0.2)" : "";
  switch (condition.f) {
    case "type":
      return `model.class = ${classId(condition.v)}`;
    case "active":
      return "model.lifecycle = active";
    case "ctx":
      return `model.context_window >= ${condition.min}${soft}`;
    case "open":
      return `model.weights_openness ${condition.v ? "=" : "!="} open_weights${soft}`;
    case "commercial":
      return `licence.commercial_use in {permitted, permitted_with_conditions}${soft}`;
    case "bench":
      return `${slug(condition.b)} >= ${condition.min}${condition.indep ? " @independent" : ""}${soft}`;
    case "task$":
      return `offering.cost_per_task <= ${condition.max}${soft}`;
    case "in$":
      return `offering.price.input <= ${condition.max}${soft}`;
    case "resid":
      return `offering.region in {${condition.v}}${soft}`;
    case "ret0":
      return `offering.data.zero_retention = true${soft}`;
    case "ttft":
      return `offering.speed.time_to_first_token <= ${condition.max}${soft}`;
    case "tps":
      return `offering.speed.throughput >= ${condition.min}${soft}`;
    case "origin":
      return `origin.lab_jurisdiction not in {${condition.ex.join(", ")}}${soft}`;
    case "rel":
      return `${slug(condition.b)} >= model(${condition.ref})${soft}`;
    case "facet":
      return `${condition.facet} ${condition.op} ${compactValue(condition.value)}${soft}`;
  }
}

function taskType(task: string | undefined): DecisionSpec["task_type"] {
  const text = (task ?? "").toLowerCase();
  if (/\bbug|fix|defect/.test(text)) return "bug_fix";
  if (/\btest/.test(text)) return "test_writing";
  if (/\bdoc|readme/.test(text)) return "docs";
  if (/\bmigrat|upgrade/.test(text)) return "migration";
  if (/\bperformance|latency|fast/.test(text)) return "performance";
  if (/\bsecurity|vulnerab/.test(text)) return "security_fix";
  if (/\breview|audit/.test(text)) return "review";
  if (/\banaly|research/.test(text)) return "analysis";
  if (/\bdata|transform|convert/.test(text)) return "data_transform";
  if (/\bconfig|infra|deploy/.test(text)) return "config_infra";
  if (/\brefactor/.test(text)) return "refactor";
  if (/\bfeature|build|implement/.test(text)) return "new_feature";
  // No task text, or none that names a task type: omit it rather than guess.
  return undefined;
}

function capabilities(spec: Spec): DecisionSpec["capabilities"] {
  if (spec.domain) return { [spec.domain]: "required" };
  const type = spec.conds.find(
    (condition): condition is Extract<Cond, { f: "type" }> => condition.f === "type",
  )?.v;
  if (type === "llm") return { software_engineering: "required" };
  if (type === "embed" || type === "rerank") return { retrieval: "required" };
  if (type === "vision") return { vision_documents: "required" };
  if (type === "speech") return { multilingual: "preferred" };
  return undefined;
}

export function toDecisionSpec(
  spec: Spec,
  explain: "none" | "summary" | "full",
): DecisionSpec {
  const weights: Record<string, number> = {};
  if (spec.w.cap > 0)
    weights[usesDomainEstimate(spec) ? spec.domain : slug(spec.bench)] = spec.w.cap;
  if (spec.w.cost > 0) weights["-offering.cost_per_task"] = spec.w.cost;
  if (spec.w.speed > 0) weights["offering.speed.throughput"] = spec.w.speed;
  const task_type = taskType(spec.task);
  return {
    spec_version: 1,
    snapshot: "latest",
    ...(task_type ? { task_type } : {}),
    capabilities: capabilities(spec),
    task_tokens: { input: Math.round(spec.tokIn), output: Math.round(spec.tokOut) },
    where: spec.conds.map(contractCondition),
    optimize: { weights },
    unknowns: "default",
    explain,
    limit: 500,
    ...(spec.access ? { access: spec.access } : {}),
  };
}

function sameOffering(left: OfferingRef, right: OfferingRef): boolean {
  return (
    left.model === right.model &&
    left.provider === right.provider &&
    left.region === right.region &&
    left.tier === right.tier
  );
}

/**
 * Each record's source URLs. From 1.4 origins and shown facts name sources by
 * ID into `decision.sources`; before, origins listed URLs. An ID the table
 * does not list resolves to nothing, so its value is not shown.
 */
function sourceRecords(decision: Decision): Map<string, string[]> {
  const urls = new Map(decision.sources.map((source) => [source.id, source.url]));
  const resolve = (ids: string[]) =>
    ids.flatMap((id) => {
      const url = urls.get(id);
      return url === undefined ? [] : [url];
    });
  const byRecord = new Map<string, Set<string>>();
  const add = (records: string[], sources: string[]) => {
    for (const record of records) {
      const known = byRecord.get(record) ?? new Set<string>();
      sources.forEach((source) => known.add(source));
      byRecord.set(record, known);
    }
  };
  for (const origin of decision.number_origins)
    add(origin.records, [...origin.sources, ...resolve(origin.source_ids)]);
  for (const candidate of decision.top) {
    for (const fact of candidate.facts)
      add(fact.record_id ? [fact.record_id] : (fact.records ?? []), resolve(fact.source_ids));
    for (const estimate of candidate.hardware_estimates ?? [])
      add(estimate.records, resolve(estimate.source_ids));
  }
  return new Map(
    [...byRecord].map(([record, sources]) => [record, [...sources].sort()]),
  );
}

function numberFact(
  facts: Decision["top"][number]["facts"],
  facet: string,
  sources: Map<string, string[]>,
): number | null {
  const fact = facts.find((item) => item.facet === facet);
  if (
    !fact ||
    typeof fact.value !== "number" ||
    !fact.record_id ||
    !sources.get(fact.record_id)?.length
  )
    return null;
  return fact.value;
}

function factDay(
  facts: Decision["top"][number]["facts"],
  facet: string,
): string | undefined {
  return facts.find((item) => item.facet === facet)?.verified_at;
}

function stringFact(
  facts: Decision["top"][number]["facts"],
  facet: string,
  sources: Map<string, string[]>,
): string | null {
  const fact = facts.find((item) => item.facet === facet);
  if (
    !fact ||
    typeof fact.value !== "string" ||
    !fact.record_id ||
    !sources.get(fact.record_id)?.length
  )
    return null;
  return fact.value;
}

function engineCost(
  facts: Decision["top"][number]["facts"],
): { cost?: number; costFormula?: string } {
  const fact = facts.find((item) => item.facet === "offering.cost_per_task");
  return fact && typeof fact.value === "number" && fact.formula
    ? { cost: fact.value, costFormula: fact.formula }
    : {};
}

/** A summary has no `top`: $ per task is the ranked result's contribution, if ranked on it. */
function contributionCost(
  result: Decision["results"][number] | undefined,
): { cost?: number; costFormula?: string } {
  const part = result?.contributions.find(
    (item) => item.dimension.replace(/^-/, "") === "offering.cost_per_task",
  );
  return part && typeof part.raw_value === "number" && part.formula
    ? { cost: part.raw_value, costFormula: part.formula }
    : {};
}

/** A summary has no `top`: a ranked result's evidence, and what its contributions used. */
function resultEvidence(result: Decision["results"][number] | undefined): EvidenceItem[] {
  if (!result) return [];
  const items = [
    ...result.evidence.flatMap((group) => group.items),
    ...result.contributions.flatMap((part) => part.evidence),
  ];
  const seen = new Set<string>();
  return items.filter((item) => {
    const key = item.record_id ?? `${item.benchmark}|${item.value}|${item.source}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function uiEvidence(item: EvidenceItem): Evidence {
  return {
    b: item.benchmark,
    v: item.value,
    ci: null,
    by: item.measured_by === "provider_self_report" ? "lab" : "indep",
    date: item.date,
    effort: item.effort ?? "not available",
    harness: item.harness ?? "not available",
    who: item.measured_by,
    src: item.source,
    ...(item.citation ? { cited: true } : {}),
    loading: item.loading,
    estimateWeight: item.estimate_weight,
    recencyWeight: item.recency_weight,
    requestedDomain: item.requested_domain,
  };
}

function testsFor(
  spec: Spec,
  state: 1 | 0 | -1,
  unknown: string[],
  reason: string,
  notApplicable: { facet: string; reason: string }[],
  passedEveryMust = false,
): Test[] {
  // The objective removes a row a hard condition set aside as unknown as well as a row that passed
  // every condition (MODEL-649). Only counts that show it removed kept rows prove the Musts passed.
  const byObjective = passedEveryMust && state === -1 &&
    isObjectiveCondition(conditionWithoutSentence(reason));
  return spec.conds.map((condition) => {
    const rendered = contractCondition(condition);
    const facet = rendered.split(" ", 1)[0];
    const inapplicable = notApplicable.find((item) => item.facet === facet);
    const na = inapplicable
      ? { na: notApplicableLine(facetName(facet), inapplicable.reason) }
      : {};
    if (byObjective) return { s: 1, ...na };
    if (state === -1 && reason.includes(rendered))
      return { s: -1, why: renderContractCondition(reason), ...na };
    // A condition on a fact that does not apply never counts as unknown.
    if (inapplicable) return { s: 1, ...na };
    if (state === 0 && unknown.some((item) => item === facet || rendered.includes(item)))
      return { s: 0, why: `${renderUnknownFacets(unknown)} not known` };
    return {
      s: state === 1 ? 1 : 0,
      why: state === 0 ? renderContractCondition(reason) : undefined,
    };
  });
}

function modelAndOffering(
  decision: Decision,
  offeringRef: OfferingRef,
  sources: Map<string, string[]>,
  names: Names,
): { model: Model; offering: Offering; evidence: Evidence[] } {
  const values = decision.top.find((candidate) => sameOffering(candidate.offering, offeringRef));
  // Without a top entry (a summary decision), fall back to the ranked result.
  const result = values
    ? undefined
    : decision.results.find((candidate) => sameOffering(candidate.offering, offeringRef));
  const facts = values?.facts ?? [];
  const modelId = offeringRef.model;
  const [lab, tail] = modelId.split("/", 2);
  const named = names.models[modelId];
  const provider = offeringRef.provider && (names.providers[offeringRef.provider] ?? offeringRef.provider);
  const priceIn = numberFact(facts, "offering.price.input", sources);
  const priceOut = numberFact(facts, "offering.price.output", sources);
  const ttft = numberFact(facts, "offering.speed.time_to_first_token", sources);
  const throughput = numberFact(facts, "offering.speed.throughput", sources);
  const retention = numberFact(facts, "offering.data.retention", sources);
  const className = stringFact(facts, "model.class", sources);
  const openness = stringFact(facts, "model.weights_openness", sources);
  const lifecycle = stringFact(facts, "model.lifecycle", sources);
  const licence = stringFact(facts, "licence.commercial_use", sources);
  const evidence = values
    ? values.evidence.flatMap((group) => group.items.map(uiEvidence))
    : resultEvidence(result).map(uiEvidence);
  const offering: Offering = {
    id: [offeringRef.provider, modelId, offeringRef.region, offeringRef.tier]
      .filter((part) => part !== null)
      .join("/"),
    provider: provider ?? "Provider not available",
    regions: offeringRef.region ? [valueLabel("offering.region", offeringRef.region)] : null,
    in: priceIn,
    out: priceOut,
    ...(priceIn !== null && factDay(facts, "offering.price.input")
      ? { inVerified: factDay(facts, "offering.price.input") } : {}),
    ...(priceOut !== null && factDay(facts, "offering.price.output")
      ? { outVerified: factDay(facts, "offering.price.output") } : {}),
    ttft,
    tps: throughput,
    ret: retention,
    ...(values ? engineCost(facts) : contributionCost(result)),
  };
  const open = openness === null ? null : openness === "open_weights";
  const model: Model = {
    id: tail ?? modelId,
    // A name the card does not give is shown as the ID, never made from the slug.
    name: named?.display_name ?? modelId,
    lab,
    labName: named?.lab_name ?? named?.lab ?? lab,
    origin: stringFact(facts, "origin.lab_jurisdiction", sources),
    type: CLASS_TO_TYPE[className ?? named?.class ?? ""] ?? null,
    status: lifecycle === "active" || lifecycle === "retired" ? lifecycle : null,
    open,
    lic: licence === null ? null : valueLabel("licence.commercial_use", licence),
    commercial: null,
    ctx: numberFact(facts, "model.context_window", sources),
    rel: stringFact(facts, "model.release_date", sources),
    in: priceIn ?? 0,
    out: priceOut,
    ttft,
    tps: throughput,
    hosts: provider ? [provider] : [],
    bench: evidence,
    offerings: [offering],
  };
  return { model, offering, evidence };
}

/**
 * $ per task. The engine's `offering.cost_per_task` when the decision shows it;
 * otherwise the same formula (docs/decision-contract.md) over the engine's prices.
 */
function costPerTask(offering: Offering, spec: Spec): number | null {
  if (offering.cost !== undefined) return offering.cost;
  if (offering.in === null || offering.out === null) return null;
  return (spec.tokIn * offering.in + spec.tokOut * offering.out) / 1_000_000;
}

function benchmarkDefinition(
  decision: Decision,
  benchmark: string,
): BenchDef {
  const item = decision.top
    .flatMap((candidate) => candidate.evidence)
    .flatMap((group) => group.items)
    .find((evidence) => evidence.benchmark === benchmark);
  const dimension = decision.results
    .flatMap((result) => result.contributions)
    .find((contribution) => contribution.dimension.replace(/^-/, "") === benchmark)
    ?.dimension;
  const decimals = item && !Number.isInteger(item.value) ? 2 : 0;
  return {
    unit: item?.unit ?? "unit not recorded",
    pct: item?.unit === "percent",
    d: decimals,
    hi: dimension ? !dimension.startsWith("-") : true,
    types: ALL_TYPES,
  };
}

function axisValue(row: Row, axis: Axis): number | null {
  switch (axis) {
    case "task$":
      return row.cost;
    case "in$":
      return row.best.o.in;
    case "ttft":
      return row.best.o.ttft;
    case "tps":
      return row.tps;
    case "ctx":
      return row.m.ctx;
  }
}

function rankedRow(
  decision: Decision,
  result: Decision["results"][number],
  spec: Spec,
  sources: Map<string, string[]>,
  names: Names,
): RankedRow {
  const { model, offering, evidence } = modelAndOffering(
    decision,
    result.offering,
    sources,
    names,
  );
  const boardMode = spec.boardWeights !== undefined;
  const selected = evidence.find((item) => item.b === spec.bench) ?? null;
  const estimate = usesDomainEstimate(spec)
    ? result.estimates?.find((item) => item.domain === spec.domain) ?? null
    : null;
  const estimatePart = estimate
    ? result.contributions.find(
        (item) => item.dimension.replace(/^-/, "") === estimate.domain,
      )
    : null;
  const estimateItems = estimatePart?.evidence ?? [];
  const provenance =
    estimateItems[0] ?? result.evidence.flatMap((group) => group.items)[0];
  if (!boardMode && selected === null && estimate === null)
    throw new Error(
      `${result.offering.model} has no sourced ${spec.bench} evidence in this decision`,
    );
  if (estimate !== null && selected === null && provenance === undefined)
    throw new Error(`${result.offering.model} has an estimate without sourced evidence`);
  const estimateEvidence = estimate
    ? {
        b: spec.bench,
        v: estimate.value,
        ci: Math.max(
          estimate.value - estimate.interval[0],
          estimate.interval[1] - estimate.value,
        ),
        by: (estimateItems.length > 0 &&
          estimateItems.every(
            (item) => item.measured_by === "provider_self_report",
          )
            ? "lab"
            : "indep") as Evidence["by"],
        date:
          estimateItems.map((item) => item.date).sort().at(-1) ??
          selected?.date ??
          provenance!.date,
        effort: estimate.effort ?? "mixed",
        harness: estimate.harness ?? "mixed",
        who: "capability model",
        src: estimateItems[0]?.source ?? selected?.src ?? provenance!.source,
      }
    : null;
  const capability = estimateEvidence ?? selected;
  const norm = {
    cap:
      result.contributions.find(
        (item) =>
          item.dimension.replace(/^-/, "") ===
          (usesDomainEstimate(spec) ? spec.domain : spec.bench),
      )
        ?.value ?? 0,
    cost:
      result.contributions.find((item) =>
        ["offering.cost_per_task", "offering.price.input"].includes(
          item.dimension.replace(/^-/, ""),
        ),
      )?.value ?? 0,
    speed:
      result.contributions.find(
        (item) => item.dimension.replace(/^-/, "") === "offering.speed.throughput",
      )?.value ?? 0,
  };
  const parts = {
    cap: norm.cap * spec.w.cap,
    cost: norm.cost * spec.w.cost,
    speed: norm.speed * spec.w.speed,
  };
  const notApplicable = notApplicableFacets(decision, result.offering);
  const test = testsFor(spec, 1, [], "", notApplicable);
  const top = decision.top.find((candidate) => sameOffering(candidate.offering, result.offering));
  // A ranked candidate's contributions arrive on `results[].contributions` (decision/explain.py); `top[].contributions` is kept for responses that carry them there.
  const noCredit = [...(top?.contributions ?? []), ...result.contributions].filter(
    (item) => item.preference_status === "not_applicable",
  );
  return {
    m: model,
    offs: [
      {
        o: offering,
        t: test,
        fails: [],
        unks: [],
        softs: [],
        s: 1,
        cost: costPerTask(offering, spec),
      },
    ],
    status: 1,
    best: {
      o: offering,
      t: test,
      fails: [],
      unks: [],
      softs: [],
      s: 1,
      cost: costPerTask(offering, spec),
    },
    dropAt: -1,
    capR: capability,
    cap: capability?.v ?? null,
    cost: costPerTask(offering, spec),
    tps: offering.tps,
    labOnly: capability?.by === "lab",
    // One row per model: show the engine's per-model rank, which has no gaps
    // (offering ranks skip a model's other offerings). Older saved answers lack it.
    rank: result.model_rank ?? result.rank,
    score: parts.cap + parts.cost + parts.speed,
    parts,
    norm,
    ...(notApplicable.length ? { notApplicableFacets: notApplicable } : {}),
    ...(noCredit.length
      ? { noCreditFacets: [...new Set(noCredit.map((item) => item.dimension.replace(/^-/, "")))] }
      : {}),
  };
}

/**
 * The facts that do not apply to an offering's model, once each: from `top[]` (`full`) and
 * from its `by_model` offering, which carries them at every level.
 */
function notApplicableFacets(
  decision: Decision,
  ref: OfferingRef,
): { facet: string; reason: string }[] {
  const shown = decision.top.find((candidate) => sameOffering(candidate.offering, ref));
  const viewed = decision.by_model
    .flatMap((entry) => entry.offerings)
    .find((item) => sameOffering(item.offering, ref));
  return [
    ...(shown?.not_applicable_facets ?? []),
    ...(viewed?.not_applicable_facets ?? []),
  ].filter((item, index, all) => all.findIndex((other) => other.facet === item.facet) === index);
}

/** True when the objective's funnel step removed only rows that passed every hard condition. */
export function objectiveRemovedOnlyKeptRows(decision: Decision): boolean {
  const step = decision.eliminated.funnel.find((item) => isObjectiveCondition(item.condition ?? ""));
  if (!step) return false;
  const rows = decision.eliminated.models.filter(
    (row) => conditionWithoutSentence(row.condition) === step.condition,
  ).length;
  return step.before - step.after === rows;
}

function unrankedRow(
  decision: Decision,
  offeringRef: OfferingRef,
  spec: Spec,
  sources: Map<string, string[]>,
  state: 0 | -1,
  unknown: string[],
  why: string,
  names: Names,
  passedEveryMust = false,
): Row {
  const { model, offering, evidence } = modelAndOffering(
    decision,
    offeringRef,
    sources,
    names,
  );
  const selected = spec.boardWeights === undefined
    ? evidence.find((item) => item.b === spec.bench) ?? null
    : null;
  const notApplicable = notApplicableFacets(decision, offeringRef);
  const tests = testsFor(spec, state, unknown, why, notApplicable, passedEveryMust);
  const failed = tests.flatMap((test, index) => (test.s === -1 ? [index] : []));
  const unresolved = tests.flatMap((test, index) => (test.s === 0 ? [index] : []));
  const off = {
    o: offering,
    t: tests,
    fails: failed,
    unks: unresolved,
    softs: [],
    s: state,
    cost: costPerTask(offering, spec),
  };
  return {
    m: model,
    offs: [off],
    status: state,
    best: off,
    dropAt: failed[0] ?? -1,
    capR: selected,
    cap: selected?.v ?? null,
    cost: off.cost,
    tps: offering.tps,
    labOnly: selected?.by === "lab",
    unrankedWhy: state === -1 ? renderContractCondition(why) : why,
    ...(notApplicable.length ? { notApplicableFacets: notApplicable } : {}),
  };
}

interface CandidateRow<T extends Row = Row> {
  row: T;
  ref: OfferingRef;
  hasOffering: boolean;
}

function rowModel(row: Row): string {
  return `${row.m.lab}/${row.m.id}`;
}

function consolidateRows<T extends Row>(
  base: CandidateRow<T>[],
  candidates: CandidateRow[],
  claimed: Set<string>,
): T[] {
  const seen = new Set<string>();
  const consolidated: T[] = [];
  for (const candidate of base) {
    const model = rowModel(candidate.row);
    if (claimed.has(model) || seen.has(model)) continue;
    seen.add(model);
    const variants = candidates.filter(
      (item) => rowModel(item.row) === model && item.hasOffering,
    );
    const members = variants.length > 0
      ? variants
      : candidates.filter((item) => rowModel(item.row) === model);
    const offerings = [
      ...new Map(members.map((item) => [item.row.best.o.id, item.row.best])).values(),
    ];
    consolidated.push({
      ...candidate.row,
      m: {
        ...candidate.row.m,
        offerings: offerings.map((offering) => offering.o),
      },
      offs: offerings,
    });
  }
  consolidated.forEach((row) => claimed.add(rowModel(row)));
  return consolidated;
}

function refKey(ref: OfferingRef): string {
  return [ref.model, ref.provider, ref.region, ref.tier].map((part) => part ?? "").join("|");
}

/**
 * The engine's `by_model` view, mapped onto the page's rows: which offerings
 * sit under which model, and in what state, is the engine's answer, not the
 * page's. Decisions older than 2.5 have no view and use `consolidateRows`.
 */
function rowsFromEngineView<T extends Row>(
  decision: Decision,
  status: "ranked" | "may_qualify" | "eliminated",
  candidates: CandidateRow[],
  offeringStatuses: ReadonlySet<string>,
): T[] {
  const byRef = new Map<string, CandidateRow>();
  for (const candidate of candidates) {
    if (!byRef.has(refKey(candidate.ref))) byRef.set(refKey(candidate.ref), candidate);
  }
  const rows: T[] = [];
  for (const entry of decision.by_model) {
    if (entry.status !== status) continue;
    const members = entry.offerings.flatMap((item) => {
      const candidate = offeringStatuses.has(item.status) ? byRef.get(refKey(item.offering)) : undefined;
      return candidate ? [candidate] : [];
    });
    const lead = members[0];
    if (!lead) continue;
    const offerings = [
      ...new Map(members.map((item) => [item.row.best.o.id, item.row.best])).values(),
    ];
    rows.push({
      ...lead.row,
      m: { ...lead.row.m, offerings: offerings.map((offering) => offering.o) },
      offs: offerings,
    } as T);
  }
  return rows;
}

function offeringKey(ref: OfferingRef): string {
  return JSON.stringify(ref);
}

function offeringId(ref: OfferingRef): string {
  return [ref.provider, ref.model, ref.region, ref.tier]
    .filter((part) => part !== null)
    .join("/");
}

function pareto(rows: RankedRow[], axis: Axis, highY: boolean): Row[] {
  const ordered = rows
    .filter((row) => axisValue(row, axis) !== null && row.cap !== null)
    .slice()
    .sort((left, right) => {
      const a = axisValue(left, axis) ?? 0;
      const b = axisValue(right, axis) ?? 0;
      const lowX = axis !== "tps" && axis !== "ctx";
      return (lowX ? a - b : b - a) || (highY ? (right.cap ?? 0) - (left.cap ?? 0) : (left.cap ?? 0) - (right.cap ?? 0));
    });
  const frontier: Row[] = [];
  let best = highY ? -Infinity : Infinity;
  for (const row of ordered) {
    const value = row.cap ?? (highY ? -Infinity : Infinity);
    if ((highY && value > best) || (!highY && value < best)) {
      frontier.push(row);
      best = value;
    }
  }
  return frontier;
}

function winningStrip(
  rows: RankedRow[],
  axis: Axis,
  highCapability: boolean,
): AdapterDecision["winning_strip"] {
  const values = rows.flatMap((row) => {
    const value = axisValue(row, axis);
    return value === null ? [] : [value];
  });
  if (!values.length) return [];
  const low = Math.min(...values);
  const high = Math.max(...values);
  const lowAxis = axis !== "tps" && axis !== "ctx";
  const out: AdapterDecision["winning_strip"] = [];
  for (let index = 0; index < 60; index += 1) {
    const threshold = low + ((high - low) * index) / 59;
    const row = rows
      .filter((candidate) => {
        const value = axisValue(candidate, axis);
        return value !== null && (lowAxis ? value <= threshold : value >= threshold);
      })
      .sort((left, right) =>
        highCapability
          ? (right.cap ?? -Infinity) - (left.cap ?? -Infinity)
          : (left.cap ?? Infinity) - (right.cap ?? Infinity),
      )[0];
    const last = out.at(-1);
    if (last && last.row === row) last.count += 1;
    else out.push({ row, start: index, count: 1 });
  }
  return out;
}

function shortlist(rows: RankedRow[], spec: Spec): FullEval["shortlist"] {
  const measured = rows.filter((row) => row.cap !== null && row.cost !== null);
  const value = measured
    .slice()
    .sort(
      (left, right) =>
        (right.cap ?? 0) / (right.cost ?? Infinity) -
        (left.cap ?? 0) / (left.cost ?? Infinity),
    )[0];
  const clears = measured
    .filter((row) => spec.bar === null || spec.bar === undefined || (row.cap ?? -Infinity) >= spec.bar)
    .sort((left, right) => (left.cost ?? Infinity) - (right.cost ?? Infinity))[0];
  return {
    top: rows[0],
    value,
    clears,
    open: rows.find((row) => row.m.open === true),
    bar: spec.bar ?? null,
  };
}

export function mapDecisionToViewModel(
  decision: Decision,
  spec: Spec,
  options: {
    axis: Axis;
    dismissed: string[];
    questions?: Question[];
    /** The benchmarks to offer, from the published vocabulary (real mode). */
    benchmarks?: Record<string, BenchDef>;
    /** Display and lab names, from the published vocabulary (real mode). */
    models?: ModelNames;
    /** Provider display names, from the published vocabulary (real mode). */
    providers?: Readonly<Record<string, string>>;
  },
): AdapterDecision {
  const sources = sourceRecords(decision);
  const objectiveKeptOnly = objectiveRemovedOnlyKeptRows(decision);
  const names: Names = { models: options.models ?? {}, providers: options.providers ?? {} };
  // Funnels and eliminations are counted per model from 1.6. Name the versions
  // before it, so each new minor is model-grained without an edit here.
  const modelGrained = !["1.1", "1.2", "1.3", "1.4", "1.5"].includes(decision.contract_version);
  const rawFeasible: CandidateRow<RankedRow>[] = decision.results.map((result) => ({
    row: rankedRow(decision, result, spec, sources, names),
    ref: result.offering,
    hasOffering: result.offering.provider !== null,
  }));
  const rawMay: CandidateRow[] = decision.may_qualify.map((candidate) => {
    const ref = candidate.offering ?? {
      model: candidate.model,
      provider: null,
      region: null,
      tier: null,
    };
    return {
      row: unrankedRow(
        decision,
        ref,
        spec,
        sources,
        0,
        candidate.unknown,
        `${renderUnknownFacets(candidate.unknown)} not known`,
        names,
      ),
      ref,
      hasOffering: ref.provider !== null,
    };
  });
  const groupedEliminations = decision.eliminated.model_groups.flatMap((group) => [
    ...(group.model_elimination ? [group.model_elimination] : []),
    ...group.offerings.map((offering) => ({ ...offering, model: group.model })),
  ]);
  const legacyEliminations = [
    ...new Map(decision.eliminated.models.map((row) => {
      const ref = row.offering ?? { model: row.model, provider: null, region: null, tier: null };
      return [offeringKey(ref), row];
    })).values(),
  ];
  const rawExcluded: CandidateRow[] = (
    modelGrained ? groupedEliminations : legacyEliminations
  ).map((eliminated) => {
    const ref = eliminated.offering ?? {
      model: eliminated.model,
      provider: null,
      region: null,
      tier: null,
    };
    return {
      row: unrankedRow(
        decision,
        ref,
        spec,
        sources,
        -1,
        [],
        eliminated.condition,
        names,
        objectiveKeptOnly,
      ),
      ref,
      hasOffering: ref.provider !== null,
    };
  });
  const rawRows: CandidateRow[] = [...rawFeasible, ...rawMay, ...rawExcluded];
  let feasible: RankedRow[];
  let may: Row[];
  let excluded: Row[];
  if (decision.by_model.length > 0) {
    const everything = spec.boardWeights === undefined ? rawRows : rawFeasible;
    feasible = rowsFromEngineView<RankedRow>(
      decision,
      "ranked",
      everything,
      spec.boardWeights === undefined
        ? new Set(["ranked", "may_qualify", "eliminated"])
        : new Set(["ranked"]),
    );
    may = rowsFromEngineView(decision, "may_qualify", rawRows, new Set(["may_qualify", "eliminated"]));
    excluded = rowsFromEngineView(decision, "eliminated", rawRows, new Set(["eliminated"]));
  } else {
    const claimed = new Set<string>();
    feasible = consolidateRows(
      rawFeasible,
      spec.boardWeights === undefined ? rawRows : rawFeasible,
      claimed,
    );
    feasible.forEach((row) => claimed.add(rowModel(row)));
    may = consolidateRows(rawMay, rawRows, claimed);
    excluded = consolidateRows(rawExcluded, rawRows, claimed);
  }
  const rows = [...feasible, ...may, ...excluded];
  const benchmarks = options.benchmarks ? { ...options.benchmarks } : Object.fromEntries(
    [...new Set(decision.top.flatMap((candidate) => candidate.evidence.flatMap((group) => group.items.map((item) => item.benchmark))))].map(
      (benchmark) => [benchmark, benchmarkDefinition(decision, benchmark)],
    ),
  );
  if (!benchmarks[spec.bench]) benchmarks[spec.bench] = benchmarkDefinition(decision, spec.bench);
  if (
    usesDomainEstimate(spec) &&
    decision.results.some((result) =>
      result.estimates?.some((item) => item.domain === spec.domain),
    )
  ) {
    benchmarks[spec.bench] = {
      unit: "capability score",
      pct: false,
      d: 2,
      hi: true,
      types: ALL_TYPES,
    };
  }
  const bench = benchmarks[spec.bench];
  const constrainedTypes = selectedModelTypes(spec);
  const selectedTypes = constrainedTypes ?? new Set<TypeKey>(["llm"]);
  const hasPublishedClasses = Object.values(options.models ?? {}).some(
    (model) => model.class !== undefined,
  );
  const canvasRows = feasible.filter((row) =>
    (row.m.type !== null && selectedTypes.has(row.m.type)) ||
      (!hasPublishedClasses && row.m.type === null && row.cap !== null),
  );
  const canvasClassExcluded = feasible.filter((row) => !canvasRows.includes(row));
  const frontier = pareto(canvasRows, options.axis, bench.hi);
  const firstStep = decision.eliminated.funnel[0];
  const legacyRefs = new Map<string, OfferingRef>();
  [...decision.results.map((row) => row.offering),
    ...decision.may_qualify.map((row) => row.offering ?? {
      model: row.model, provider: null, region: null, tier: null,
    }),
    ...decision.eliminated.models.map((row) => row.offering ?? {
      model: row.model, provider: null, region: null, tier: null,
    })].forEach((ref) => legacyRefs.set(offeringKey(ref), ref));
  const population = modelGrained ? {
    models: firstStep?.models_before ?? rows.length,
    offerings: firstStep?.offerings_before ?? rows.flatMap((row) => row.offs).length,
  } : {
    models: new Set([...legacyRefs.values()].map((ref) => ref.model)).size,
    offerings: legacyRefs.size,
  };
  const legacyEliminated = new Set<string>();
  const steps: FunnelStep[] = decision.eliminated.funnel.map((step) => {
    if (modelGrained) return {
      label: renderContractCondition(step.condition),
      n: step.models_after,
      may: step.models_may_qualify,
      condition: step.condition,
    };
    decision.eliminated.models
      .filter((row) => row.condition === step.condition)
      .forEach((row) => legacyEliminated.add(offeringKey(row.offering ?? {
        model: row.model, provider: null, region: null, tier: null,
      })));
    return {
      label: renderContractCondition(step.condition),
      n: new Set([...legacyRefs].flatMap(([key, ref]) =>
        legacyEliminated.has(key) ? [] : [ref.model])).size,
      may: step.may_qualify,
      condition: step.condition,
    };
  });
  // The objective's step (MODEL-639) is no spec condition: it stays after every condition's.
  const objectiveSteps = steps.filter((step) => isObjectiveCondition(step.condition ?? ""));
  const funnel: FunnelStep[] = [
    { label: "All models", n: population.models, may: 0 },
    ...steps.filter((step) => !objectiveSteps.includes(step)),
  ];
  // A condition the engine did not return removed nothing: it keeps the count before it.
  while (funnel.length <= spec.conds.length)
    funnel.push({ label: "Condition not returned", n: funnel[funnel.length - 1].n, may: 0 });
  funnel.push(...objectiveSteps);
  const nearMisses: NearMiss[] = decision.near_misses.flatMap((miss) => {
    if (miss.offering.provider === null) return [];
    const row = excluded.find(
      (candidate) => rowModel(candidate) === miss.offering.model,
    );
    const conditionIndex = spec.conds.findIndex(
      (condition) => contractCondition(condition) === miss.condition,
    );
    if (!row || conditionIndex < 0) return [];
    const offering = row.offs.find((candidate) => candidate.o.id === offeringId(miss.offering));
    if (!offering) return [];
    if (!modelGrained && (
      row.best.o.id !== offeringId(miss.offering) ||
      row.best.fails.length !== 1 ||
      row.best.fails[0] !== conditionIndex
    )) return [];
    return [
      {
        row,
        ci: conditionIndex,
        cond: spec.conds[conditionIndex] ?? { f: "active" },
        why: `${renderContractCondition(miss.condition)}: ${[
          ...(miss.value === null ? miss.values : [miss.value]),
        ]
          .map((value) => (miss.facet ? valueWithUnit(miss.facet, String(value)) : String(value)))
          .join(", ")}`,
        relaxed: null,
        off: offering,
      },
    ];
  });
  const evalView: FullEval = {
    rows,
    inScope: [...feasible, ...may],
    feasible,
    may,
    excluded,
    funnel,
    frontier: frontier.map((row) => row.m.id),
    shortlist: shortlist(feasible, spec),
    insep: (row) => {
      if (row?.cap == null || row.capR?.ci == null) return [];
      const { cap } = row,
        interval = row.capR.ci;
      // A row with no capability interval has nothing to overlap with: under a
      // price-only Prefer some ranked rows carry no capability evidence at all.
      return feasible.filter(
        (other) =>
          other !== row &&
          other.cap != null &&
          other.capR?.ci != null &&
          Math.abs(other.cap - cap) <= other.capR.ci + interval,
      );
    },
    nearMisses,
    costs: decision.constraint_costs.map((cost, index) => ({
      i: index,
      c: spec.conds[index] ?? { f: "active" },
      label: renderContractCondition(cost.condition),
      pts: cost.gain[usesDomainEstimate(spec) ? spec.domain : spec.bench] ?? null,
      unlocks: cost.admits,
      bestAlt: undefined,
    })),
    tip: undefined,
  };
  const notPlotted = axisRecord((axis) =>
    [...canvasClassExcluded, ...canvasRows
      .filter((row) => axisValue(row, axis) === null || row.cap === null)
    ].map((row) => row.m.lab + "/" + row.m.id),
  );
  return {
    ...decision,
    population,
    explanation: evalView,
    nearMisses,
    questions: (options.questions ?? []).filter(
      (question) => !options.dismissed.includes(question.id),
    ),
    frontier,
    canvas_rows: canvasRows,
    canvas_class_excluded: canvasClassExcluded,
    winning_strip: winningStrip(canvasRows, options.axis, bench.hi),
    benchmarks,
    not_plotted: notPlotted,
    available_axes: axisRecord((axis) =>
      canvasRows.some((row) => axisValue(row, axis) !== null && row.cap !== null),
    ),
  };
}

function axisRecord<T>(value: (axis: Axis) => T): Record<Axis, T> {
  return {
    "task$": value("task$"),
    "in$": value("in$"),
    ttft: value("ttft"),
    tps: value("tps"),
    ctx: value("ctx"),
  };
}
