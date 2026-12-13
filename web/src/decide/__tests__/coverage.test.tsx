import { render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import fixtureJson from "../__fixtures__/full-decision.json";
import App from "../App";
import { decisionSchema } from "../adapter/contract";
import { registerProviders, renderContractCondition } from "../adapter/condition-label";
import { encodeSpec } from "../state/spec";
import { mapDecisionToViewModel } from "../adapter/view-model";
import { lineupCoverage, uncollectedFacets } from "../vocabulary/coverage";
import { EMPTY_DECISIONS, EMPTY_SPECS } from "./empty-specs";
import { json, realVocabulary, routeFetch } from "./vocab-fixtures";

const answered = decisionSchema.parse(fixtureJson);

describe("what the verified lineup covers, when a decision is empty", () => {
  it("says there are no speech models yet, from the counts (Q20)", () => {
    const c = lineupCoverage(EMPTY_DECISIONS.q20, EMPTY_SPECS.q20, realVocabulary)!;
    expect(c.needed).toEqual([
      "Type: transcriber — the lineup has no speech recognition models yet",
    ]);
    expect(c.covers).toContain("32 models as of 2026-09-25, 29 with verified evidence");
    expect(c.covers).toContain("25 text generators");
    expect(c.covers).toContain("4 embedding models");
    expect(c.covers).toContain("No speech recognition models yet.");
    // Dropping the type would change the question: it is never offered.
    expect(c.relax).toEqual([]);
    expect(c.relaxTo).toEqual([]);
  });

  it("says hardware fit is not recorded, and how many may qualify (Q17)", () => {
    const c = lineupCoverage(EMPTY_DECISIONS.q17, EMPTY_SPECS.q17, realVocabulary)!;
    expect(c.needed).toEqual([
      "Fits hardware: nvidia rtx 4090 — not recorded for any of the 32 models yet; " +
        "6 models may qualify once it is recorded",
    ]);
    expect(c.covers).toContain("25 text generators with verified software engineering evidence");
    expect(c.relax.map((r) => r.index)).toEqual([3]);
  });

  it("gives the closest value the lineup has for a limit nothing meets (Q10)", () => {
    const c = lineupCoverage(EMPTY_DECISIONS.q10, EMPTY_SPECS.q10, realVocabulary)!;
    const closest = Math.min(
      ...EMPTY_DECISIONS.q10.eliminated.models
        .filter((m) => m.condition === "offering.price.input <= 0.2")
        .map((m) => Number(m.value)),
    );
    expect(c.needed[0]).toMatch(/^Input price: at most \$0\.2 \/ 1M tokens — none of the \d+ remaining models; the closest is /);
    expect(c.needed[0]).toContain(`$${closest} / 1M tokens`);
    expect(c.needed[0]).toContain("1 model may qualify");
    // The price cap, never the type: the smallest change first, in real units.
    expect(c.relaxTo).toEqual([
      {
        index: 3,
        cond: { f: "in$", max: 0.75 },
        label: "Input price: at most $0.75 / 1M tokens",
        admits: 2,
      },
    ]);
    expect(c.relax).toEqual([{ index: 3, label: "Input price: at most $0.2 / 1M tokens" }]);
    expect(JSON.stringify(c)).not.toContain("Type:");
  });

  it("says a required value is not collected yet instead of an empty list (MODEL-628)", () => {
    const base = EMPTY_DECISIONS.q17;
    const unknown = ["offering.speed.throughput"];
    const objectiveGap = {
      ...base,
      warnings: ["data_not_collected"],
      relax: ["no model that meets the requirements has a value for offering.speed.throughput"],
      eliminated: {
        ...base.eliminated,
        funnel: base.eliminated.funnel.map((step) => ({ ...step, after: 3, may_qualify: 0 })),
      },
      may_qualify: [
        { model: "lab/a", offering: null, unknown, warnings: [] },
        { model: "lab/b", offering: null, unknown, warnings: [] },
      ],
    };
    const spec = { ...EMPTY_SPECS.q17, w: { cap: 0, cost: 0, speed: 1 } };
    const c = lineupCoverage(objectiveGap, spec, realVocabulary)!;
    expect(c.needed).toHaveLength(1);
    expect(c.needed[0]).toMatch(
      /— no data yet for any model that meets the other conditions, so ModelSpec cannot rank on it; 2 models may qualify once it is recorded$/,
    );

    // A row a gate set aside is not what stopped the ranking, even when its facet is weighted.
    const gatedObjective = {
      ...objectiveGap,
      relax: [
        "no model that meets the requirements has a value for model.context_window, offering.speed.throughput",
      ],
      eliminated: {
        ...base.eliminated,
        funnel: [{ ...base.eliminated.funnel[0], condition: "model.context_window >= 1000", after: 1, may_qualify: 1 }],
      },
      may_qualify: [
        { model: "lab/a", offering: null, unknown, warnings: [] },
        { model: "lab/b", offering: null, unknown: ["model.context_window"], warnings: [] },
      ],
    };
    expect(uncollectedFacets(gatedObjective)).toEqual(["offering.speed.throughput"]);

    const gate = { ...base, warnings: ["data_not_collected"] };
    expect(uncollectedFacets(gate)).toEqual(["model.fits_hardware"]);
    expect(lineupCoverage(gate, EMPTY_SPECS.q17, realVocabulary)!.needed).toEqual([
      "Fits hardware: nvidia rtx 4090 — not recorded for any of the 32 models yet; " +
        "6 models may qualify once it is recorded",
    ]);
    expect(uncollectedFacets(base)).toEqual([]);
  });

  it("is not shown for an answered decision, or without published coverage", () => {
    expect(lineupCoverage(answered, EMPTY_SPECS.q10, realVocabulary)).toBeNull();
    expect(
      lineupCoverage(EMPTY_DECISIONS.q20, EMPTY_SPECS.q20, { ...realVocabulary, coverage: null }),
    ).toBeNull();
  });
});

describe("provider display names", () => {
  it("names the provider as the registry does wherever an offering appears", () => {
    const view = mapDecisionToViewModel(EMPTY_DECISIONS.q17, EMPTY_SPECS.q17, {
      axis: "task$",
      dismissed: [],
      providers: realVocabulary.providers,
    });
    const shown = view.explanation.may.flatMap((row) => row.m.offerings.map((o) => o.provider));
    expect(shown).toContain("Z.ai API");
    expect(shown).not.toContain("zai");
  });

  it("names providers in condition labels", () => {
    registerProviders(realVocabulary.providers);
    expect(renderContractCondition("offering.provider in {anthropic, zai}")).toBe(
      "Provider: Anthropic API or Z.ai API",
    );
  });
});

describe("the empty-result panel on the page", () => {
  beforeEach(() => history.replaceState(null, "", "/decide/details/"));
  afterEach(() => vi.unstubAllGlobals());

  it("never offers to drop the type (Q20)", async () => {
    vi.stubGlobal(
      "fetch",
      routeFetch({ vocabulary: () => json(realVocabulary), decide: () => json(EMPTY_DECISIONS.q20) }),
    );
    history.replaceState(null, "", "/decide/details/" + encodeSpec(EMPTY_SPECS.q20, "task$"));
    render(<App />);
    const panel = await screen.findByRole("region", { name: "Lineup coverage" });
    expect(panel).toHaveTextContent("the lineup has no speech recognition models yet");
    expect(within(panel).queryByRole("button", { name: /Type:/ })).not.toBeInTheDocument();
  });
});

it("says a fact applies to no model, never 'any of the 0 models' (MODEL-649)", () => {
  // Synthetic: only the wording is under test.
  const v = { ...realVocabulary, facets: realVocabulary.facets.map((f) =>
    f.id === "model.fits_hardware" ? { ...f, known: 0, of: 0 } : f) };
  expect(lineupCoverage(EMPTY_DECISIONS.q17, EMPTY_SPECS.q17, v)!.needed).toEqual([
    "Fits hardware: nvidia rtx 4090 — does not apply to any model in the lineup",
  ]);
});

/** q10 with the objective's step last, as the engine writes it once the objective removed a row. */
function withObjectiveStep(raw: typeof EMPTY_DECISIONS.q10) {
  raw.eliminated.funnel.push({
    ...structuredClone(raw.eliminated.funnel.at(-1)!),
    condition: "max model.max_output_tokens", before: 0, after: 0, may_qualify: 0,
    models_before: 0, models_after: 0, offerings_before: 0, offerings_after: 0,
    models_may_qualify: 0, offerings_may_qualify: 0,
  });
  return raw;
}

it("gives no line for a condition whose set-aside models the objective removed (MODEL-649)", () => {
  const raw = withObjectiveStep(structuredClone(EMPTY_DECISIONS.q10));
  const first = raw.eliminated.funnel[0];
  expect(first.after).toBeGreaterThan(0);
  first.may_qualify = 1;
  const facet = first.condition.split(" ", 1)[0];
  expect(raw.may_qualify.some((m) => m.unknown.includes(facet))).toBe(false);
  expect(lineupCoverage(raw, EMPTY_SPECS.q10, realVocabulary)!.needed).toEqual(
    lineupCoverage(EMPTY_DECISIONS.q10, EMPTY_SPECS.q10, realVocabulary)!.needed);
});

it("without the objective's step, keeps the line of a step whose set-aside rows a later condition removed, as main does", () => {
  const raw = structuredClone(EMPTY_DECISIONS.q10);
  const first = raw.eliminated.funnel[0];
  first.may_qualify = 1;
  const facet = first.condition.split(" ", 1)[0];
  expect(raw.may_qualify.some((m) => m.unknown.includes(facet))).toBe(false);
  const [price] = lineupCoverage(EMPTY_DECISIONS.q10, EMPTY_SPECS.q10, realVocabulary)!.needed;
  const needed = lineupCoverage(raw, EMPTY_SPECS.q10, realVocabulary)!.needed;
  expect(needed).toHaveLength(2);
  expect(needed[0].startsWith(`${renderContractCondition(first.condition)} — none of the `)).toBe(true);
  expect(needed[1]).toBe(price);
});

it("with the objective's step, keeps the line of a step one listed model is still unknown on", () => {
  const raw = withObjectiveStep(structuredClone(EMPTY_DECISIONS.q10));
  const step = raw.eliminated.funnel[2];
  expect(step.after).toBeGreaterThan(0);
  step.may_qualify = 1;
  const facet = step.condition.split(" ", 1)[0];
  raw.may_qualify.push({ ...structuredClone(raw.may_qualify[0]), model: "lab/listed", unknown: [facet] });
  const needed = lineupCoverage(raw, EMPTY_SPECS.q10, realVocabulary)!.needed;
  const line = needed.find((text) => text.startsWith(`${renderContractCondition(step.condition)} — `));
  expect(line).toBeDefined();
  expect(line!.endsWith("1 model may qualify once it is recorded")).toBe(true);
});

it("with the objective's step, keeps the line of a step that names no single fact", () => {
  const raw = withObjectiveStep(structuredClone(EMPTY_DECISIONS.q10));
  const step = raw.eliminated.funnel[1];
  expect(step.after).toBeGreaterThan(0);
  step.condition = "known(model.release_date)";
  step.may_qualify = 1;
  const needed = lineupCoverage(raw, EMPTY_SPECS.q10, realVocabulary)!.needed;
  expect(needed.some((text) => text.startsWith(`${renderContractCondition(step.condition)} — `))).toBe(true);
});
