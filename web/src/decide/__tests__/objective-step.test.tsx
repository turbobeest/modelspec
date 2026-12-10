// MODEL-639: a max or min objective removes the rows its fact does not apply to, as one
// last funnel step that is not a spec condition. Synthetic: a 3.0 sample with that step added.
import { render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import compactJson from "../__fixtures__/compact-full.json";
import { decisionSchema } from "../adapter/contract";
import { facetName, isObjectiveCondition, renderContractCondition } from "../adapter/condition-label";
import { notApplicableLine } from "../adapter/not-applicable";
import { mapDecisionToViewModel, objectiveRemovedOnlyKeptRows } from "../adapter/view-model";
import { Field } from "../components/Field";
import { Why } from "../components/Why";
import type { Spec } from "../engine/types";
import { baseSpec } from "../state/spec";
import { lineupCoverage } from "../vocabulary/coverage";
import { REASON } from "./not-applicable-sample";
import { realVocabulary } from "./vocab-fixtures";

const OBJECTIVE = "max model.max_output_tokens";
const SENTENCE = `Maximum output tokens does not apply to this model: ${REASON}.`;

/** The sample with the objective's funnel step; `removed` rows are the objective's eliminations. */
function objectiveSample(removed: number) {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any -- a wire sample, edited in place
  const d = structuredClone(compactJson) as any;
  const last = d.eliminated.funnel.at(-1);
  d.eliminated.funnel.push({
    condition: OBJECTIVE,
    before: last.after, after: last.after - removed, may_qualify: 0,
    models_before: last.models_after, models_after: last.models_after - removed,
    offerings_before: last.offerings_after, offerings_after: last.offerings_after - removed,
    models_may_qualify: 0, offerings_may_qualify: 0,
  });
  const gone = d.results.slice(d.results.length - removed);
  d.results = d.results.slice(0, d.results.length - removed);
  for (const row of gone)
    d.eliminated.models.push({
      ...structuredClone(d.eliminated.models[0]),
      model: row.offering.model, offering: row.offering, value: null, unit: null, records: [],
      condition: `${OBJECTIVE}; ${SENTENCE}`, not_applicable: ["model.max_output_tokens"],
    });
  return d;
}

const view = (raw: unknown, spec: Spec) =>
  mapDecisionToViewModel(decisionSchema.parse(raw), spec, { axis: "task$", dismissed: [] });

it("words a max or min objective, alone and with its not-applicable sentence", () => {
  expect(renderContractCondition(OBJECTIVE)).toBe("Maximum output tokens applies (ranked highest first)");
  expect(renderContractCondition("min offering.price.input")).toBe("Input price applies (ranked lowest first)");
  expect(renderContractCondition(`${OBJECTIVE}; ${SENTENCE}`)).toBe(
    `Maximum output tokens applies (ranked highest first); ${SENTENCE}`,
  );
  expect(renderContractCondition(OBJECTIVE)).not.toMatch(/^Max /);
  expect(isObjectiveCondition(OBJECTIVE)).toBe(true);
  expect(isObjectiveCondition("min offering.price.input")).toBe(true);
  expect(isObjectiveCondition("model.max_output_tokens >= 8000")).toBe(false);
  expect(isObjectiveCondition("quality >= 60 @independent")).toBe(false);
});

it("shows the objective's step last, after every condition's", () => {
  const spec: Spec = { ...baseSpec, bench: "quality" };
  const funnel = view(objectiveSample(1), spec).explanation.funnel;
  expect(funnel.map((step) => step.label)).toEqual([
    "All models",
    renderContractCondition("model.class = text-generator"),
    renderContractCondition("quality >= 60 @independent"),
    "Maximum output tokens applies (ranked highest first)",
  ]);
  expect(funnel.at(-1)?.n).toBe(2);
});

it("keeps unreturned conditions before the objective's step, never in its place", () => {
  const spec: Spec = { ...baseSpec, bench: "quality", conds: [...baseSpec.conds, { f: "ctx", min: 1000 }] };
  const labels = view(objectiveSample(1), spec).explanation.funnel.map((step) => step.label);
  expect(labels.slice(-2)).toEqual(["Condition not returned", "Maximum output tokens applies (ranked highest first)"]);
});

it("never marks the objective's step as a condition the engine added", () => {
  const spec: Spec = { ...baseSpec, bench: "quality", boardWeights: { quality: 1 } };
  render(<Field decision={view(objectiveSample(1), spec)} spec={spec} onAdd={vi.fn()}
    onDismiss={vi.fn()} showQuestions={false} boardOnly />);
  const narrowing = screen.getByRole("region", { name: "Narrowing" });
  const step = within(narrowing).getByText("Maximum output tokens applies (ranked highest first)");
  expect(step.closest("li")).not.toHaveClass("engine-added");
  expect(narrowing).not.toHaveTextContent("Added by the engine: Maximum output tokens");
  // A step that is not one of the spec's conditions still says so.
  expect(within(narrowing).getByText(
    `Added by the engine: ${renderContractCondition("quality >= 60 @independent")}`,
  )).toBeInTheDocument();
});

it("counts the rows the objective removed when it leaves nothing to rank", () => {
  const raw = objectiveSample(3);
  raw.status = "no_feasible";
  raw.answer = null;
  raw.bands = null;
  const spec: Spec = { ...baseSpec, bench: "quality" };
  const coverage = lineupCoverage(decisionSchema.parse(raw), spec, realVocabulary);
  expect(coverage?.needed).toEqual([
    "Maximum output tokens applies (ranked highest first) — none of the 3 remaining models",
  ]);
});

it("says the objective's fact applies to no model when the vocabulary counts it over none", () => {
  const raw = objectiveSample(3);
  raw.status = "no_feasible";
  raw.answer = null;
  raw.bands = null;
  const spec: Spec = { ...baseSpec, bench: "quality" };
  // Synthetic: only the wording is under test.
  const v = { ...realVocabulary, facets: realVocabulary.facets.map((f) =>
    f.id === "model.max_output_tokens" ? { ...f, known: 0, of: 0 } : f) };
  expect(lineupCoverage(decisionSchema.parse(raw), spec, v)?.needed).toEqual([
    "Maximum output tokens applies (ranked highest first) — does not apply to any model in the lineup",
  ]);
});

/** Makes the sample's last objective row an elimination in `by_model` and `model_groups`; returns its model. */
function excludedByObjective(raw: ReturnType<typeof objectiveSample>): string {
  const removed = raw.eliminated.models.at(-1);
  raw.eliminated.model_groups.push({ model: removed.model, model_elimination: null, offerings: [removed] });
  const entry = raw.by_model.find((row: { model: string }) => row.model === removed.model);
  Object.assign(entry, { status: "eliminated", rank: null, cost_per_task: null });
  Object.assign(entry.offerings[0], { status: "eliminated", rank: null, reason: removed.condition });
  return removed.model;
}

it("shows every Must condition passed for a row the objective removed, and the objective as the cause", () => {
  const raw = objectiveSample(1);
  const model = excludedByObjective(raw);
  const spec: Spec = { ...baseSpec, bench: "quality" };
  const decision = view(raw, spec);
  const row = decision.explanation.excluded.find((r) => `${r.m.lab}/${r.m.id}` === model);
  expect(row).toBeDefined();
  render(<Why decision={decision} spec={spec} row={row ?? null} onRelax={vi.fn()}
    onProvenance={vi.fn()} boardRanked />);
  const panel = screen.getByRole("region", { name: "Why this model" });
  const checks = within(panel).getAllByRole("listitem").filter((item) =>
    item.closest("ul.checks"));
  expect(checks).toHaveLength(spec.conds.length);
  for (const check of checks) {
    expect(check.getAttribute("aria-label")).toMatch(/: pass$/);
    expect(check).toHaveTextContent("✓");
  }
  expect(panel).toHaveTextContent("Excluded");
  expect(panel).toHaveTextContent(`${renderContractCondition(OBJECTIVE)}; ${SENTENCE}`);
});

it("does not claim a Must passed for a row the objective removed after a condition set it aside (MODEL-649)", () => {
  const raw = objectiveSample(1);
  const [gate, step] = raw.eliminated.funnel.slice(-2);
  // The engine's shape when the condition before had set the row aside: that step counts it
  // under may_qualify, and the objective's step removed no kept row.
  for (const grain of ["", "models_", "offerings_"]) {
    gate[`${grain}after`] -= 1;
    gate[`${grain}may_qualify`] = 1;
    step[`${grain}before`] = step[`${grain}after`] = gate[`${grain}after`];
  }
  const model = excludedByObjective(raw);
  const spec: Spec = { ...baseSpec, bench: "quality" };
  const decision = view(raw, spec);
  const row = decision.explanation.excluded.find((r) => `${r.m.lab}/${r.m.id}` === model)!;
  expect([row.best.fails, row.dropAt]).toEqual([[], -1]);
  render(<Why decision={decision} spec={spec} row={row} onRelax={vi.fn()} onProvenance={vi.fn()} boardRanked />);
  const panel = screen.getByRole("region", { name: "Why this model" });
  const checks = within(panel).getAllByRole("listitem").filter((item) => item.closest("ul.checks"));
  expect(checks).toHaveLength(spec.conds.length);
  for (const check of checks) {
    expect(check.getAttribute("aria-label")).toMatch(/: unknown$/);
    expect(check).toHaveTextContent("?");
  }
  expect(panel).toHaveTextContent(`${renderContractCondition(OBJECTIVE)}; ${SENTENCE}`);
  const funnel = decision.explanation.funnel;
  expect(funnel.at(-1)?.label).toBe("Maximum output tokens applies (ranked highest first)");
  expect(funnel.slice(-2).map((entry) => [entry.n, entry.may])).toEqual([[2, 1], [2, 0]]);
});

/** The objective's last removed row as one the condition before had set aside: that step counts it under may_qualify. */
function setAsideBeforeTheObjective(raw: ReturnType<typeof objectiveSample>) {
  const [gate, step] = raw.eliminated.funnel.slice(-2);
  for (const grain of ["", "models_", "offerings_"]) {
    gate[`${grain}after`] -= 1;
    gate[`${grain}may_qualify`] = 1;
    step[`${grain}before`] = gate[`${grain}after`];
  }
}

it("does not claim a Must passed when the objective removed a kept row and a set-aside row (MODEL-649)", () => {
  const raw = objectiveSample(2);
  setAsideBeforeTheObjective(raw);
  const model = excludedByObjective(raw);
  expect(objectiveRemovedOnlyKeptRows(decisionSchema.parse(raw))).toBe(false);
  const spec: Spec = { ...baseSpec, bench: "quality" };
  const decision = view(raw, spec);
  const row = decision.explanation.excluded.find((r) => `${r.m.lab}/${r.m.id}` === model)!;
  for (const test of row.best.t) expect(test.s).not.toBe(1);
  render(<Why decision={decision} spec={spec} row={row} onRelax={vi.fn()} onProvenance={vi.fn()} boardRanked />);
  const panel = screen.getByRole("region", { name: "Why this model" });
  const checks = within(panel).getAllByRole("listitem").filter((item) => item.closest("ul.checks"));
  expect(checks).toHaveLength(spec.conds.length);
  for (const check of checks) {
    expect(check.getAttribute("aria-label")).not.toMatch(/: pass$/);
    expect(check).not.toHaveTextContent("✓");
  }
});

it("prints no bare separators for an offering whose conditions are unknown with no reason", () => {
  const raw = objectiveSample(1);
  setAsideBeforeTheObjective(raw);
  const model = excludedByObjective(raw);
  const spec: Spec = { ...baseSpec, bench: "quality" };
  const decision = view(raw, spec);
  const row = decision.explanation.excluded.find((r) => `${r.m.lab}/${r.m.id}` === model)!;
  expect(row.best.t.every((test) => test.s === 0 && !test.why)).toBe(true);
  render(<Why decision={decision} spec={spec} row={row} onRelax={vi.fn()} onProvenance={vi.fn()} boardRanked />);
  const panel = screen.getByRole("region", { name: "Why this model" });
  const notes = [...panel.querySelectorAll(".offerings tbody td:last-child small")];
  expect(notes.length).toBeGreaterThan(0);
  for (const note of notes) expect(note.textContent).toBe("");
});

it("carries the dash onto a row the objective removed, for a condition whose fact does not apply", () => {
  const raw = objectiveSample(1);
  const model = excludedByObjective(raw);
  const entry = raw.by_model.find((r: { model: string }) => r.model === model);
  entry.offerings[0].not_applicable_facets = [{ facet: "feature.tool_calling", reason: REASON }];
  const spec: Spec = { ...baseSpec, bench: "quality", conds: [...baseSpec.conds,
    { f: "facet", facet: "feature.tool_calling", op: "=", value: true, soft: true }] };
  const row = view(raw, spec).explanation.excluded.find((r) => `${r.m.lab}/${r.m.id}` === model)!;
  expect(row.best.t.at(-1)).toEqual({
    s: 1, na: notApplicableLine(facetName("feature.tool_calling"), REASON) });
  expect(row.best.t.slice(0, -1).every((test) => test.s === 1 && test.na === undefined)).toBe(true);
});

it("gives an unreturned condition the count of the step before it, and never calls it engine-added", () => {
  const conds = [...baseSpec.conds, { f: "ctx" as const, min: 1000 }];
  const spec: Spec = { ...baseSpec, bench: "quality", conds };
  const funnel = view(objectiveSample(1), spec).explanation.funnel;
  expect(funnel.map((step) => [step.label, step.n, step.may])).toEqual([
    ["All models", 4, 0],
    [renderContractCondition("model.class = text-generator"), 4, 0],
    [renderContractCondition("quality >= 60 @independent"), 3, 0],
    ["Condition not returned", 3, 0],
    [renderContractCondition(OBJECTIVE), 2, 0],
  ]);
  const board: Spec = { ...spec, boardWeights: { quality: 1 } };
  render(<Field decision={view(objectiveSample(1), board)} spec={board} onAdd={vi.fn()}
    onDismiss={vi.fn()} showQuestions={false} boardOnly />);
  const narrowing = screen.getByRole("region", { name: "Narrowing" });
  const filler = within(narrowing).getByText("Condition not returned");
  expect(filler.closest("li")).not.toHaveClass("engine-added");
  expect(narrowing).not.toHaveTextContent("Added by the engine: Condition not returned");
});
