import facetsYaml from "../../../../registry/facets.yaml?raw";

interface FacetPresentation {
  name: string;
  unit: string | null;
  unitId?: string;
}

const NAME_OVERRIDES: Readonly<Record<string, string>> = {
  "model.class": "Type",
  "model.context_window": "Context",
  "model.weights_openness": "Weights",
  "licence.commercial_use": "Commercial use",
  "origin.lab_jurisdiction": "Lab jurisdiction",
  "offering.provider": "Provider",
  "offering.region": "Region",
  "offering.price.input": "Input price",
  "offering.price.output": "Output price",
  "offering.speed.time_to_first_token": "Time to first token",
  "offering.speed.throughput": "Output throughput",
  "offering.data.retention": "Data retention",
  "offering.data.zero_retention": "Zero retention",
};

const UNIT_NAMES: Readonly<Record<string, string>> = {
  usd_per_1m_tokens: "$ / 1M tokens",
  tokens: "tokens",
  tokens_per_second: "tokens/s",
  milliseconds: "ms",
  parameters: "parameters",
  days: "days",
  requests_per_minute: "requests/min",
  tokens_per_minute: "tokens/min",
  percent: "%",
  monthly_active_users: "monthly active users",
  benchmark_metric: "benchmark units",
  usd_per_task: "per task",
  capability_scale: "capability scale",
};

function sentenceCase(value: string): string {
  const words = value.replaceAll(/[._-]+/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function registryPresentation(source: string): Readonly<Record<string, FacetPresentation>> {
  const facets = source.split("\nfacets:\n", 2)[1] ?? "";
  const entries: Record<string, FacetPresentation> = {};
  let id: string | null = null;
  for (const line of facets.split("\n")) {
    const nextId = /^ {2}- id: ([a-z][a-z0-9_.-]*)$/.exec(line)?.[1];
    if (nextId) {
      id = nextId;
      entries[id] = {
        name: NAME_OVERRIDES[id] ?? sentenceCase(id.split(".").at(-1) ?? id),
        unit: null,
      };
      continue;
    }
    const unit = /^ {4}unit: ([a-z0-9_]+)$/.exec(line)?.[1];
    if (id && unit) {
      entries[id] = {
        ...entries[id],
        unit: UNIT_NAMES[unit] ?? sentenceCase(unit),
        unitId: unit,
      };
    }
    const label = /^ {4}label: (.+)$/.exec(line)?.[1];
    if (id && label && !NAME_OVERRIDES[id]) entries[id] = { ...entries[id], name: label };
  }
  return entries;
}

const FACETS = registryPresentation(facetsYaml);
const BENCHMARKS = new Map<string, { name: string; percent: boolean }>();

/** Benchmark names and units from the published vocabulary (real mode). */
export function registerBenchmarks(
  rows: readonly { id: string; name: string; unit: string | null }[],
): void {
  BENCHMARKS.clear();
  for (const row of rows)
    BENCHMARKS.set(row.id, { name: row.name, percent: row.unit === "percent" });
}

const PROVIDERS = new Map<string, string>();

/** Provider display names from the published vocabulary (real mode). */
export function registerProviders(names: Readonly<Record<string, string>>): void {
  PROVIDERS.clear();
  for (const [id, name] of Object.entries(names)) PROVIDERS.set(id, name);
}

const VALUE_LABELS = new Map<string, Map<string, string>>();

/** Plain labels for enum values from the published vocabulary (real mode). */
export function registerValueLabels(
  facets: readonly { id: string; values?: readonly { value: unknown; label?: string }[] }[],
): void {
  VALUE_LABELS.clear();
  for (const row of facets) {
    const labels = new Map<string, string>();
    for (const item of row.values ?? [])
      if (typeof item.value === "string" && item.label) labels.set(item.value, item.label);
    if (labels.size) VALUE_LABELS.set(row.id, labels);
  }
}

/** What the page shows for one enum value: its label, else the value in words. */
export function valueLabel(facet: string, value: string): string {
  if (facet === "offering.provider") return providerName(value);
  return VALUE_LABELS.get(facet)?.get(value) ?? value.replaceAll(/[_-]+/g, " ");
}

export function providerName(id: string): string {
  return PROVIDERS.get(id) ?? id;
}

export function facetName(id: string): string {
  return (
    BENCHMARKS.get(id)?.name ??
    FACETS[id]?.name ??
    sentenceCase(id.split(".").at(-1) ?? id)
  );
}

function humanValue(facet: string, value: string): string {
  const bare = value.replace(/^\{(.*)\}$/, "$1");
  return bare
    .split(/,\s*/)
    .map((item) => valueLabel(facet, item))
    .join(" or ");
}

export function valueWithUnit(facet: string, value: string): string {
  const numeric = /^-?\d+(\.\d+)?(e-?\d+)?$/.test(value);
  const unitId = FACETS[facet]?.unitId;
  if (numeric && unitId === "usd_per_task") return `$${Number(value)} per task`;
  if (numeric && unitId === "usd_per_1m_tokens") return `$${Number(value)} / 1M tokens`;
  if (numeric && BENCHMARKS.get(facet)?.percent) return `${Number(value)}%`;
  const unit = FACETS[facet]?.unit;
  const formatted = numeric
    ? Number(value).toLocaleString("en-US")
    : humanValue(facet, value);
  return unit ? `${formatted} ${unit}` : formatted;
}

const MODIFIERS: readonly [RegExp, string][] = [
  [/\s+@independent\b/, "independent"],
  [/\s+@provider_self_report\b/, "lab-reported only"],
  [/\s+@direct\b/, "direct evidence"],
  [/\s+soft\([^)]*\)/, "soft"],
  [/\s+unknown\([^)]*\)/, ""],
  [/\s+@any\b/, ""],
];

/** Split trailing qualifiers and modifiers off a compact condition. */
function modifiers(condition: string): { core: string; notes: string[] } {
  let core = condition;
  const notes: string[] = [];
  for (const [re, note] of MODIFIERS)
    if (re.test(core)) {
      core = core.replace(re, "");
      if (note) notes.push(note);
    }
  return { core, notes };
}

const NOT_APPLICABLE_MARK = " does not apply to this model: ";

/**
 * Split the finished not-applicable sentence off an elimination's condition
 * (`<condition>; <label> does not apply to this model: <reason>.`).
 */
function splitNotApplicable(condition: string): { rest: string; sentence: string | null } {
  const mark = condition.indexOf(NOT_APPLICABLE_MARK);
  const cut = mark < 0 ? -1 : condition.lastIndexOf("; ", mark);
  return cut < 0
    ? { rest: condition, sentence: null }
    : { rest: condition.slice(0, cut), sentence: condition.slice(cut + 2) };
}

/** An elimination's condition without its not-applicable sentence: the funnel step's text. */
export function conditionWithoutSentence(condition: string): string {
  return splitNotApplicable(condition).rest;
}

/** How the page words a `max` or `min` objective that removed a row (MODEL-639). */
const OBJECTIVE_WORDS: Readonly<Record<"max" | "min", string>> = {
  max: "ranked highest first",
  min: "ranked lowest first",
};
const OBJECTIVE = /^(max|min) ([a-z][a-z0-9_.-]*)$/;

/**
 * True when `condition` is an objective's, as the engine writes the funnel step and the
 * eliminations of the rows it cannot rank (`decision.explain.objective_eliminations`).
 */
export function isObjectiveCondition(condition: string): boolean {
  return OBJECTIVE.test(condition);
}

export function renderContractCondition(condition: string): string {
  const { rest, sentence } = splitNotApplicable(condition);
  const { core, notes } = modifiers(rest);
  const text = renderCore(core);
  const rendered = notes.length ? `${text} · ${notes.join(" · ")}` : text;
  return sentence === null ? rendered : `${rendered}; ${sentence}`;
}

function renderCore(condition: string): string {
  const known = /^known\(([a-z][a-z0-9_.-]*)\)$/.exec(condition);
  if (known) return `Has a ${facetName(known[1]).toLowerCase()}`;

  const objective = OBJECTIVE.exec(condition);
  if (objective)
    return `${facetName(objective[2])} applies (${OBJECTIVE_WORDS[objective[1] as "max" | "min"]})`;

  const comparison = /^([a-z][a-z0-9_.-]*)\s+(not in|in|!=|<=|>=|=|<|>)\s+(.+)$/.exec(
    condition,
  );
  if (comparison) {
    const [, facet, operator, rawValue] = comparison;
    const name = facetName(facet);
    const best = /^best\((.+)\)$/.exec(rawValue);
    if (best && operator === ">=") return `${name}: within ${best[1]} of the best`;
    const value = valueWithUnit(facet, rawValue);
    switch (operator) {
      case "=":
        return `${name}: ${value}`;
      case "!=":
        return `${name}: not ${value}`;
      case "in":
        return `${name}: ${value}`;
      case "not in":
        return `${name}: exclude ${value}`;
      case ">=":
        return `${name}: at least ${value}`;
      case ">":
        return `${name}: more than ${value}`;
      case "<=":
        return `${name}: at most ${value}`;
      case "<":
        return `${name}: less than ${value}`;
    }
  }

  return sentenceCase(
    condition
      .replaceAll(/([a-z][a-z0-9_-]*(?:\.[a-z0-9_-]+)+)/g, (facet) =>
        facetName(facet),
      )
      .replaceAll("_", " "),
  );
}

export function renderUnknownFacets(facets: string[]): string {
  return facets.map((facet) => facetName(facet)).join(", ");
}
