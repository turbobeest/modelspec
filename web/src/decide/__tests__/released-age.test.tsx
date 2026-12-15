import { render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import fixtureJson from "../__fixtures__/full-decision.json";
import { decisionSchema } from "../adapter/contract";
import { mapDecisionToViewModel } from "../adapter/view-model";
import { daysAgo, utcDay } from "../adapter";
import { Why } from "../components/Why";
import { baseSpec } from "../state/spec";

afterEach(() => {
  vi.useRealTimers();
});

it("counts days to the reference day it is given", () => {
  expect(daysAgo("2026-10-01", "2026-12-05")).toBe(65);
  expect(daysAgo("2026-12-05", "2026-12-05")).toBe(0);
  expect(utcDay(new Date("2026-12-05T23:30:00-05:00"))).toBe("2026-12-06");
});

it("shows a recent release's age from the current UTC day, never a fixture date", () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-05T10:00:00Z"));
  const decision = decisionSchema.parse(fixtureJson);
  const spec = { ...baseSpec, bench: "quality" };
  const view = mapDecisionToViewModel(decision, spec, { axis: "task$", dismissed: [] });
  const base = view.explanation.feasible[0];
  expect(base).toBeDefined();
  const row = { ...base, m: { ...base.m, rel: "2026-10-01" } };

  render(<Why decision={view} spec={spec} row={row} onRelax={vi.fn()}
    onProvenance={vi.fn()} boardRanked />);

  expect(screen.getByText(/released 2026-10-01/)).toHaveTextContent(
    "released 2026-10-01 (65 days ago)",
  );
  expect(document.body).not.toHaveTextContent(/-\d+ days ago/);
});
