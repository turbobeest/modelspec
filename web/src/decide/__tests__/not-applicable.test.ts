import { expect, it } from "vitest";
import compactJson from "../__fixtures__/compact-full.json";
import { notApplicableSample } from "./not-applicable-sample";
import { decisionSchema } from "../adapter/contract";
import { renderContractCondition } from "../adapter/condition-label";

it.each(["3.0", "3.7"])("accepts decision contract %s", (v) => {
  expect(decisionSchema.safeParse({ ...compactJson, contract_version: v }).success).toBe(true);
});

it.each(["4.0", "0.9", "2", "2.", "2.x", "2.01", "2.1.1", "12.1"])("refuses %s", (v) => {
  expect(decisionSchema.safeParse({ ...compactJson, contract_version: v }).success).toBe(false);
});

it("keeps the not-applicable fields", () => {
  const d = decisionSchema.parse(notApplicableSample());
  expect(d.top[0].not_applicable_facets).toEqual([
    { facet: "feature.tool_calling", reason: "this kind of model returns vectors or scores, not generated text" },
  ]);
  expect(d.results[0].contributions.at(-1)?.preference_status).toBe("not_applicable");
  expect(d.results[0].contributions.at(-1)?.not_applicable_reason).toBe(
    "this kind of model returns vectors or scores, not generated text",
  );
  expect(d.eliminated.models[0].not_applicable).toEqual(["feature.tool_calling"]);
});

const REASON = "this kind of model returns vectors or scores, not generated text";

it.each([
  ["feature.tool_calling = true", "Tool calling"],
  ["model.max_output_tokens >= 8000", "Maximum output tokens"],
])("renders %s with the not-applicable sentence verbatim after its core", (core, label) => {
  const sentence = `${label} does not apply to this model: ${REASON}.`;
  const out = renderContractCondition(`${core}; ${sentence}`);
  expect(out).toBe(`${renderContractCondition(core)}; ${sentence}`);
  expect(out).toContain(sentence);
  expect(out).not.toContain("vectors or scores or not");
});

it("renders a condition without the suffix as before", () => {
  expect(renderContractCondition("quality >= 60 @independent")).toBe("Quality: at least 60 · independent");
});
