import { expect, it } from "vitest";
import compactJson from "../__fixtures__/compact-full.json";
import notApplicableFull from "../__fixtures__/not-applicable-full.json";
import { decisionSchema } from "../adapter/contract";

const fixture = compactJson;

it.each(["3.0", "3.7"])("accepts decision contract %s", (v) => {
  expect(decisionSchema.safeParse({ ...fixture, contract_version: v }).success).toBe(true);
});

it.each(["4.0", "0.9", "2", "2.", "2.x", "2.01", "2.1.1", "12.1"])("refuses %s", (v) => {
  expect(decisionSchema.safeParse({ ...fixture, contract_version: v }).success).toBe(false);
});

it("keeps the not-applicable fields", () => {
  const d = decisionSchema.parse(notApplicableFull);
  expect(d.top[0].not_applicable_facets).toEqual([
    { facet: "feature.tool_calling", reason: "this kind of model returns vectors or scores, not generated text" },
  ]);
  expect(d.top[0].contributions[0].preference_status).toBe("not_applicable");
  expect(d.top[0].contributions[0].not_applicable_reason).toBe(
    "this kind of model returns vectors or scores, not generated text",
  );
  expect(d.eliminated.models[0].not_applicable).toEqual(["feature.tool_calling"]);
});
