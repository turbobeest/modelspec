import { render, screen, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import notApplicableFull from "../__fixtures__/not-applicable-full.json";
import { decisionSchema } from "../adapter/contract";
import { mapDecisionToViewModel } from "../adapter/view-model";
import { DecisionTable } from "../components/DecisionTable";
import { Why } from "../components/Why";
import { baseSpec } from "../state/spec";

const spec = { ...baseSpec, bench: "quality" };
const view = () =>
  mapDecisionToViewModel(decisionSchema.parse(notApplicableFull), spec, {
    axis: "task$",
    dismissed: [],
  });

it("says a fact does not apply, once, and gives no credit instead of 'unknown'", () => {
  const decision = view();
  const top = decisionSchema.parse(notApplicableFull).top[0].offering.model;
  const row = decision.explanation.feasible.find((r) => `${r.m.lab}/${r.m.id}` === top);
  expect(row).toBeDefined();
  render(<Why decision={decision} spec={spec} row={row ?? null} onRelax={vi.fn()}
    onProvenance={vi.fn()} boardRanked />);
  const panel = screen.getByRole("region", { name: "Why this model" });
  expect(within(panel).getAllByText(
    "Tool calling does not apply to this model: this kind of model returns vectors or scores, not generated text.",
  )).toHaveLength(1);
  expect(within(panel).getAllByText(
    "Tool calling does not apply to this model, so it earned no credit for that preference.",
  )).toHaveLength(1);
  expect(panel).not.toHaveTextContent("Tool calling unknown, so it earns nothing here");
});

it("shows the eliminated row's condition unchanged", () => {
  const decision = view();
  render(<DecisionTable decision={decision} spec={spec} selected={null} onSelect={vi.fn()} />);
  const table = screen.getByRole("region", { name: "Decision table" });
  expect(within(table).getAllByText("Quality: at least 60 · independent")).toHaveLength(1);
});
