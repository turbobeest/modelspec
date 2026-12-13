import { fireEvent, render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { decisionSchema } from "../adapter/contract";
import { renderContractCondition } from "../adapter/condition-label";
import { clauseResult } from "../adapter/not-applicable";
import { mapDecisionToViewModel } from "../adapter/view-model";
import { DecisionTable } from "../components/DecisionTable";
import { Share } from "../components/Share";
import { Why } from "../components/Why";
import type { Test } from "../engine/reference";
import { baseSpec } from "../state/spec";
import type { Spec } from "../state/spec";
import compactJson from "../__fixtures__/compact-full.json";
import summaryJson from "../__fixtures__/compact-summary.json";
import { ELIMINATION_CONDITION, REASON, SUFFIX, notApplicableSample } from "./not-applicable-sample";

const spec = { ...baseSpec, bench: "quality" };
const view = (raw: unknown, using: Spec = spec) =>
  mapDecisionToViewModel(decisionSchema.parse(raw), using, { axis: "task$", dismissed: [] });

function whyPanel(raw: unknown, using: Spec = spec) {
  const decision = view(raw, using);
  const parsed = decisionSchema.parse(raw);
  const model = (parsed.top[0] ?? parsed.results[0]).offering.model;
  const row = decision.explanation.feasible.find((r) => `${r.m.lab}/${r.m.id}` === model);
  expect(row).toBeDefined();
  render(<Why decision={decision} spec={using} row={row ?? null} onRelax={vi.fn()}
    onProvenance={vi.fn()} boardRanked />);
  return screen.getByRole("region", { name: "Why this model" });
}

it("says a fact does not apply, once, with the no-credit line from results only", () => {
  const raw = notApplicableSample();
  expect(raw.top[0].contributions).toEqual([]);
  const panel = whyPanel(raw);
  expect(within(panel).getAllByText(
    "Tool calling does not apply to this model: this kind of model returns vectors or scores, not generated text.",
  )).toHaveLength(1);
  expect(within(panel).getAllByText(
    "Tool calling does not apply to this model, so it earned no credit for that preference.",
  )).toHaveLength(1);
});

it("shows the eliminated row's suffix sentence verbatim after its condition", () => {
  render(<DecisionTable decision={view(notApplicableSample())} spec={spec} selected={null} onSelect={vi.fn()} />);
  const table = screen.getByRole("region", { name: "Decision table" });
  expect(within(table).getAllByText(`Tool calling: true; ${SUFFIX}`, { exact: false })).toHaveLength(1);
});

it("keeps the field on all three elimination-row schemas", () => {
  const d = decisionSchema.parse(notApplicableSample());
  expect(d.eliminated.models[0].not_applicable).toEqual(["feature.tool_calling"]);
  expect(d.eliminated.model_groups[0].offerings[0].not_applicable).toEqual(["feature.tool_calling"]);
});

function noThroughput(listed: boolean) {
  const raw = notApplicableSample();
  raw.top.forEach((t: any) => {
    t.facts = t.facts.filter((f: any) => f.facet !== "offering.speed.throughput");
  });
  if (listed)
    raw.top[0].not_applicable_facets.push({
      facet: "offering.speed.throughput",
      reason: "this kind of model has no output stream",
    });
  return raw;
}

it("a weighted row with no range for a fact that does not apply earns nothing, not 'unknown'", () => {
  const panel = whyPanel(noThroughput(true));
  expect(within(panel).getAllByText(/not applicable, so it earns nothing here/)).toHaveLength(1);
  expect(panel).not.toHaveTextContent("unknown, so it earns nothing here");
  expect(within(panel).getAllByText(
    "Output throughput does not apply to this model: this kind of model has no output stream.",
  )).toHaveLength(1);
});

it("a weighted row with no range that is not listed still says unknown", () => {
  const panel = whyPanel(noThroughput(false));
  expect(within(panel).getAllByText(/unknown, so it earns nothing here/)).toHaveLength(1);
  expect(panel).not.toHaveTextContent("not applicable, so it earns nothing here");
});

it("a summary that carries the state only through by_model still says the fact does not apply", () => {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any -- a wire sample, edited in place
  const raw = structuredClone(summaryJson) as any;
  expect(raw.top).toEqual([]);
  const offering = raw.by_model[0].offerings[0];
  expect(offering.offering).toEqual(raw.results[0].offering);
  offering.not_applicable_facets = [{ facet: "feature.tool_calling", reason: REASON }];
  expect(decisionSchema.parse(raw).by_model[0].offerings[0].not_applicable_facets).toEqual(
    offering.not_applicable_facets);
  const panel = whyPanel(raw);
  expect(within(panel).getAllByText(
    "Tool calling does not apply to this model: this kind of model returns vectors or scores, not generated text.",
  )).toHaveLength(1);
});

const TOOLS_LINE =
  "Tool calling does not apply to this model: this kind of model returns vectors or scores, not generated text.";

/** A summary in which `lab/beta` may qualify; the state is only on its `by_model` offering. */
function mayQualifySample() {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any -- a wire sample, edited in place
  const raw = structuredClone(summaryJson) as any;
  const result = raw.results.find((row: { offering: { model: string } }) =>
    row.offering.model === "lab/beta");
  raw.results = raw.results.filter((row: unknown) => row !== result);
  raw.status = "partial";
  raw.may_qualify = [{ model: "lab/beta", offering: result.offering, unknown: ["model.release_date"] }];
  const entry = raw.by_model.find((row: { model: string }) => row.model === "lab/beta");
  Object.assign(entry, { status: "may_qualify", rank: null, cost_per_task: null });
  Object.assign(entry.offerings[0], {
    status: "may_qualify", rank: null, unknown: ["model.release_date"],
    not_applicable_facets: [{ facet: "feature.tool_calling", reason: REASON }],
  });
  return raw;
}

/** The full sample with no `top`; the state is only on the eliminated `by_model` offering. */
function eliminatedSample() {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any -- a wire sample, edited in place
  const raw = structuredClone(compactJson) as any;
  raw.top = [];
  const entry = raw.by_model.find((row: { status: string }) => row.status === "eliminated");
  entry.offerings[0].not_applicable_facets = [{ facet: "feature.tool_calling", reason: REASON }];
  return { raw, model: entry.model as string };
}

function unrankedPanel(raw: unknown, model: string, kind: "may" | "excluded", using: Spec = spec) {
  const decision = view(raw, using);
  const row = decision.explanation[kind].find((r) => `${r.m.lab}/${r.m.id}` === model);
  expect(row?.notApplicableFacets).toEqual([{ facet: "feature.tool_calling", reason: REASON }]);
  render(<Why decision={decision} spec={using} row={row ?? null} onRelax={vi.fn()}
    onProvenance={vi.fn()} boardRanked />);
  return screen.getByRole("region", { name: "Why this model" });
}

it("a may-qualify row says a fact does not apply from by_model alone, never that it is unknown", () => {
  const panel = unrankedPanel(mayQualifySample(), "lab/beta", "may");
  expect(within(panel).getAllByText(TOOLS_LINE)).toHaveLength(1);
  expect(within(panel).getAllByText(/Tool calling/)).toHaveLength(1);
  expect(panel).not.toHaveTextContent("Tool calling not known");
});

it("an eliminated row says a fact does not apply from by_model alone, never that it is unknown", () => {
  const { raw, model } = eliminatedSample();
  const panel = unrankedPanel(raw, model, "excluded");
  expect(within(panel).getAllByText(TOOLS_LINE)).toHaveLength(1);
  expect(within(panel).getAllByText(/Tool calling/)).toHaveLength(1);
  expect(panel).not.toHaveTextContent("Tool calling not known");
});

it("an unranked row without the field carries no notApplicableFacets", () => {
  const decision = view(structuredClone(compactJson));
  expect(decision.explanation.excluded.length).toBeGreaterThan(0);
  for (const row of decision.explanation.excluded) expect(row).not.toHaveProperty("notApplicableFacets");
});

const TOOLS_COND = { f: "facet" as const, facet: "feature.tool_calling", op: "=" as const, value: true };
const withTools = (soft: boolean): Spec => ({ ...spec, conds: [...spec.conds, { ...TOOLS_COND, soft }] });
const AT = spec.conds.length;   // the tool-calling condition's index
const checksOf = (panel: HTMLElement) =>
  within(panel).getAllByRole("listitem").filter((item) => item.closest("ul.checks"));
function expectMark(check: HTMLElement) {
  expect(check.getAttribute("aria-label")).toMatch(/: does not apply$/);
  expect(check.querySelector("span")).toHaveTextContent("–");
  expect(check.querySelector("span")).toHaveClass("muted");
}
const excluded = (raw: unknown, model: string, using: Spec) =>
  view(raw, using).explanation.excluded.find((r) => `${r.m.lab}/${r.m.id}` === model)!;

it("marks a soft condition on a fact that does not apply on a ranked row, not as passed", () => {
  const checks = checksOf(whyPanel(notApplicableSample(), withTools(true)));
  expect(checks).toHaveLength(AT + 1);
  expectMark(checks[AT]);
  expect(checks[AT]).toHaveTextContent(TOOLS_LINE);
  for (const check of checks.slice(0, AT)) expect(check.getAttribute("aria-label")).toMatch(/: pass$/);
});

it("marks it on a may-qualify row and never counts it as unknown", () => {
  const using = withTools(true);
  const row = view(mayQualifySample(), using).explanation.may
    .find((r) => `${r.m.lab}/${r.m.id}` === "lab/beta")!;
  expect(row.best.t[AT]).toEqual({ s: 1, na: TOOLS_LINE });
  expect(row.best.unks).toEqual([0, 1]);
  expectMark(checksOf(unrankedPanel(mayQualifySample(), "lab/beta", "may", using))[AT]);
});

it("marks the condition that removed the row when its fact does not apply, and keeps it as the cause", () => {
  const { raw, model } = eliminatedSample();
  // Point this model's elimination at the tool-calling condition, on every list that carries it.
  for (const row of [...raw.eliminated.models,
    ...raw.eliminated.model_groups.flatMap((g: any) => g.offerings)])
    if ((row.model ?? row.offering.model) === model)
      Object.assign(row, { condition: ELIMINATION_CONDITION, not_applicable: ["feature.tool_calling"] });
  raw.by_model.find((e: any) => e.model === model).offerings[0].reason = ELIMINATION_CONDITION;
  const using = withTools(false);
  const row = excluded(raw, model, using);
  expect(row.best.t[AT]).toEqual({
    s: -1, why: renderContractCondition(ELIMINATION_CONDITION), na: TOOLS_LINE });
  expect([row.best.fails, row.dropAt]).toEqual([[AT], AT]);
  const check = checksOf(unrankedPanel(raw, model, "excluded", using))[AT];
  expectMark(check);
  expect(check).not.toHaveTextContent("✕");
});

it("marks such a condition on a row another condition removed, without making it the cause", () => {
  const { raw, model } = eliminatedSample();
  const plain = excluded(raw, model, spec);
  const row = excluded(raw, model, withTools(false));
  expect(row.best.t[AT]).toEqual({ s: 1, na: TOOLS_LINE });
  expect([row.best.fails, row.dropAt]).toEqual([plain.best.fails, plain.dropAt]);
});

it("gives no mark when the row does not list the fact", () => {
  const e = view(structuredClone(compactJson), withTools(true)).explanation;
  for (const row of [...e.feasible, ...e.may, ...e.excluded])
    for (const test of row.best.t) expect(test.na).toBeUndefined();
});

it("exports the clause as 'Does not apply'", () => {
  expect([{ s: 1 }, { s: 0 }, { s: -1 }, { s: 1, na: "x" }, { s: -1, na: "x" }]
    .map((t) => clauseResult(t as Test))).toEqual(["Yes", "Unknown", "No", "Does not apply", "Does not apply"]);
});

it("puts 'Does not apply' and the sentence in the procurement review's clause export", () => {
  const using = withTools(true);
  const row = view(mayQualifySample(), using).explanation.may
    .find((r) => `${r.m.lab}/${r.m.id}` === "lab/beta")!;
  render(<Share spec={using} snapshot="snap_fixture" axis="task$" row={row} demo={false} onClose={vi.fn()} />);
  const dialog = screen.getByRole("dialog", { name: "Share" });
  fireEvent.click(within(dialog).getByRole("tab", { name: "Procurement review" }));
  const rows = within(dialog).getAllByRole("row");
  expect(rows).toHaveLength(AT + 2);
  const cells = [...rows[AT + 1].querySelectorAll("td")].map((cell) => cell.textContent);
  expect(cells.slice(1)).toEqual(["Does not apply", TOOLS_LINE]);
});
