// Synthetic: a 2.x sample with the 3.0 not-applicable fields added; only the wire shape is under test.
import compactJson from "../__fixtures__/compact-full.json";

export const REASON = "this kind of model returns vectors or scores, not generated text";
export const SUFFIX = `Tool calling does not apply to this model: ${REASON}.`;
export const ELIMINATION_CONDITION = `feature.tool_calling = true; ${SUFFIX}`;

/** A 3.0 decision, built on the paths the service uses. */
export function notApplicableSample() {
  const d = structuredClone(compactJson) as any;
  d.contract_version = "3.0";
  // A ranked candidate's contributions arrive on `results`, not on `top`.
  d.results[0].contributions.push({
    dimension: "feature.tool_calling",
    weight: null,
    value: null,
    normalisation: null,
    evidence: [],
    preferred_value: true,
    preference_status: "not_applicable",
    not_applicable_reason: REASON,
  });
  d.top[0].not_applicable_facets = [{ facet: "feature.tool_calling", reason: REASON }];
  const group = d.eliminated.model_groups[0];
  // This sample's group has no `model_elimination` (null); the offering row carries it.
  const rows = [d.eliminated.models[0], group.offerings[0], ...(group.model_elimination ? [group.model_elimination] : [])];
  for (const row of rows) {
    row.condition = ELIMINATION_CONDITION;
    row.not_applicable = ["feature.tool_calling"];
  }
  return d;
}
