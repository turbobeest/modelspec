import { z } from "zod";

import decisionContract from "../../docs/decision-contract.schema.json";

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

const hardwareIdentifier = z.string().min(1).max(512).regex(/\S/).nullable().optional();
export const hardwareFitInput = z.object({
  model: hardwareIdentifier,
  sku: hardwareIdentifier,
  device_count: z.number().int().min(1).max(1024).nullable().optional(),
  memory: z.number().positive().max(1_000_000).nullable().optional()
    .describe("Optional memory override in decimal GB per device"),
  runtime: hardwareIdentifier,
  quantisation: hardwareIdentifier,
  batch: z.number().int().min(1).max(1_000_000).nullable().optional(),
  context: z.number().int().min(1).max(1_000_000_000).nullable().optional(),
}).strict();

const compareModelsInput = z.object({
  models: z.array(z.string().max(128).regex(/^[a-z0-9][a-z0-9._-]*\/[a-z0-9][a-z0-9._-]*$/))
    .min(2).max(4)
    .refine(models => new Set(models).size === models.length, "models must be distinct")
    .describe("2 to 4 distinct catalogue ids, such as openai/gpt-5-6, in caller order"),
}).strict();

const compareModelsJsonSchema = z.toJSONSchema(compareModelsInput);
export const compareModelsToolInput = {
  "~standard": {
    version: 1 as const,
    vendor: "modelspec",
    validate(value: unknown) {
      const parsed = compareModelsInput.safeParse(value);
      return parsed.success ? { value: parsed.data } : { issues: [{
        message: "Expected only models: 2 to 4 distinct lowercase lab/model ids, at most 128 characters each.",
      }] };
    },
    jsonSchema: {
      input: () => compareModelsJsonSchema,
      output: () => compareModelsJsonSchema,
    },
  },
};

export const rankInput = z
  .object({
    use_case: z
      .string()
      .describe("Ranking profile id, as published in /api/rank/profiles.json"),
    environment: z
      .object({
        hardware: z.string().nullable().optional(),
        hosting: z.enum(["local", "self_hosted", "managed_api"]).nullable().optional(),
        runtime: z.string().nullable().optional(),
      })
      .strict()
      .optional(),
    constraints: z
      .object({
        open_weights: z.boolean().nullable().optional(),
        max_cost_per_million_input_tokens: z.number().nullable().optional(),
        price_sensitivity: z.number().nullable().optional(),
        include_rehosts: z.boolean().nullable().optional(),
      })
      .strict()
      .optional(),
    limit: z.number().int().min(0).max(100).optional(),
  })
  .passthrough();

export const policyInput = z
  .object({
    policy: z
      .object({
        name: z.string().optional(),
        licence: z
          .object({
            allowed: z.array(z.string()).optional(),
            prohibited: z.array(z.string()).optional(),
          })
          .strict()
          .optional(),
        origin: z
          .object({
            permitted_countries: z.array(z.string()).optional(),
            prohibited_countries: z.array(z.string()).optional(),
          })
          .strict()
          .optional(),
        residency: z
          .object({
            required_regions: z.array(z.string()).optional(),
            match: z.enum(["any", "all"]).optional(),
          })
          .strict()
          .optional(),
        commercial_use: z
          .object({
            required: z.boolean().optional(),
            accept_restricted: z.boolean().optional(),
          })
          .strict()
          .optional(),
      })
      .passthrough(),
    require_no_undetermined: z.boolean().optional(),
    models: z.array(z.string()).optional(),
    platforms: z.array(z.string()).optional(),
    verdicts: z.array(z.enum(["pass", "fail", "undetermined"])).optional(),
    limit: z.number().int().min(0).max(500).optional(),
    offset: z.number().int().min(0).optional(),
  })
  .passthrough();

/** MODEL-221. The same fields /v1/feedback accepts, minus `client`, which is always "mcp". */
export const feedbackInput = z
  .object({
    rating: z
      .enum(["reliable", "unreliable", "trustworthy", "untrustworthy", "confusing"])
      .describe("How the answer held up when you acted on it."),
    decision_id: z
      .string()
      .regex(/^dec_[0-9A-Za-z]{8,64}$/)
      .optional()
      .describe("The decision_id of the answer this is about."),
    note: z
      .string()
      .max(1000)
      .optional()
      .describe("Optional. What was wrong or right. Never a prompt, a key or personal details."),
    trying_to_decide: z
      .string()
      .max(300)
      .optional()
      .describe("Optional. What you were trying to decide."),
    template: z
      .string()
      .regex(/^[a-z0-9][a-z0-9-]{0,63}$/)
      .optional()
      .describe("Optional. The decision template you used."),
  })
  .strict();

type JsonSchemaObject = Exclude<
  Parameters<typeof z.fromJSONSchema>[0],
  boolean
>;

export const DECIDE_DEFAULTS = {
  explain: "none",
  limit: 10,
  fields: ["model_rank", "cost_per_task", "estimates", "p_best"],
};

/** Row fields the engine fills when explain is summary or full. Mirrors decision/bounded.py. */
export const EXPLAIN_ROW_FIELDS = ["contributions", "evidence"] as const;

// Same arm as qa.contracts.CONDITION_UNION. A changed shape is refused, not served long.
const CONDITION_UNION = [
  { type: "string" },
  { $ref: "#/$defs/Compare" },
  { $ref: "#/$defs/Window" },
  { $ref: "#/$defs/InSet" },
  { $ref: "#/$defs/Known" },
  { $ref: "#/$defs/AnyOf" },
  { $ref: "#/$defs/AllOf" },
  { $ref: "#/$defs/NotOf" },
];
const CONDITION_DEF_REFS = new Set(
  CONDITION_UNION.flatMap((item) => ("$ref" in item ? [item.$ref] : [])),
);
const SCHEMA_MAPS = ["properties", "patternProperties", "$defs", "definitions", "dependentSchemas"];
const SCHEMA_NODES = [
  "items", "additionalProperties", "unevaluatedProperties", "unevaluatedItems",
  "contains", "not", "if", "then", "else", "propertyNames", "additionalItems",
];
const SCHEMA_ARRAYS = ["anyOf", "oneOf", "allOf", "prefixItems"];

function jsonEqual(left: unknown, right: unknown): boolean {
  if (Object.is(left, right)) return true;
  if (Array.isArray(left) || Array.isArray(right)) {
    if (!Array.isArray(left) || !Array.isArray(right) || left.length !== right.length) return false;
    return left.every((item, index) => jsonEqual(item, right[index]));
  }
  if (!isRecord(left) || !isRecord(right)) return false;
  const keys = Object.keys(left);
  if (keys.length !== Object.keys(right).length) return false;
  return keys.every((key) => Object.hasOwn(right, key) && jsonEqual(left[key], right[key]));
}

function citesCondition(value: unknown[]): boolean {
  return value.some((item) => (
    isRecord(item) && typeof item.$ref === "string" && CONDITION_DEF_REFS.has(item.$ref)
  ));
}

function replaceKey(node: Record<string, unknown>, oldKey: string, newKey: string, value: unknown): void {
  const rebuilt: Record<string, unknown> = {};
  for (const [key, child] of Object.entries(node)) {
    rebuilt[key === oldKey ? newKey : key] = key === oldKey ? value : child;
  }
  for (const key of Object.keys(node)) delete node[key];
  Object.assign(node, rebuilt);
}

function compactInPlace(node: unknown): number {
  // `title` inside properties or patternProperties is a field name, not the keyword.
  if (Array.isArray(node)) return node.reduce((found, item) => found + compactInPlace(item), 0);
  if (!isRecord(node)) return 0;
  let found = 0;
  for (const key of SCHEMA_MAPS) {
    const child = node[key];
    if (!isRecord(child)) continue;
    for (const sub of Object.values(child)) found += compactInPlace(sub);
  }
  for (const key of SCHEMA_NODES) {
    if (key in node) found += compactInPlace(node[key]);
  }
  for (const key of SCHEMA_ARRAYS) {
    const value = node[key];
    if (!Array.isArray(value)) continue;
    if (key === "anyOf" && jsonEqual(value, CONDITION_UNION)) {
      replaceKey(node, "anyOf", "$ref", "#/$defs/Condition");
      found += 1;
      continue;
    }
    if (citesCondition(value)) {
      throw new Error(
        "decision condition union changed; refusing to serve the uncompacted decide schema",
      );
    }
    for (const item of value) found += compactInPlace(item);
  }
  if ("title" in node) delete node.title;
  if ("default" in node && node.default === null) delete node.default;
  return found;
}

function addCondition(schema: unknown): void {
  if (!isRecord(schema) || !isRecord(schema.$defs)) {
    throw new Error("hoisted condition union but the decide schema has no $defs");
  }
  schema.$defs.Condition = { anyOf: structuredClone(CONDITION_UNION) };
}

/** Drop null defaults and titles, and alias the repeated condition union. */
export function compactDecideSchema<T>(schema: T): T {
  const compacted = structuredClone(schema);
  if (compactInPlace(compacted) > 0) addCondition(compacted);
  return compacted;
}

function decisionSpecJsonSchema(): JsonSchemaObject {
  if (
    decisionContract.$schema !== "https://json-schema.org/draft/2020-12/schema" ||
    !("DecideRequest" in decisionContract.$defs)
  ) {
    throw new Error("decision-contract.schema.json has no decision Spec definition");
  }
  const available = new Map(Object.entries(decisionContract.$defs));
  const definitions: Record<string, (typeof decisionContract.$defs)[keyof typeof decisionContract.$defs]> = {};
  const pending = ["DecideRequest"];
  while (pending.length) {
    const name = pending.pop();
    if (name === undefined || name in definitions) continue;
    const definition = available.get(name);
    if (definition === undefined) throw new Error(`Missing decision definition ${name}`);
    definitions[name] = definition;
    for (const match of JSON.stringify(definition).matchAll(/#\/\$defs\/([^" ]+)/g)) {
      pending.push(match[1]);
    }
  }
  const schema = {
    $schema: decisionContract.$schema,
    $defs: {
      ...definitions,
      DecideRequest: {
        ...decisionContract.$defs.DecideRequest,
        properties: {
          ...decisionContract.$defs.DecideRequest.properties,
          explain: { ...decisionContract.$defs.DecideRequest.properties.explain, default: DECIDE_DEFAULTS.explain },
          limit: { ...decisionContract.$defs.DecideRequest.properties.limit, default: DECIDE_DEFAULTS.limit },
          fields: { ...decisionContract.$defs.DecideRequest.properties.fields, default: DECIDE_DEFAULTS.fields },
        },
      },
    },
    $ref: "#/$defs/DecideRequest",
  };
  return compactDecideSchema(schema) as JsonSchemaObject;
}

const decisionSpecSchema = decisionSpecJsonSchema();
export const decisionSpecInput = {
  "~standard": {
    version: 1 as const,
    vendor: "modelspec",
    validate(value: unknown) {
      // The Worker validates structure and facets together and returns recovery examples.
      return { value };
    },
    jsonSchema: {
      input: () => decisionSpecSchema,
      output: () => decisionSpecSchema,
    },
  },
};

/**
 * The MCP default path always requests the bounded representation.
 * explain "summary" or "full" keeps explanation-bearing row fields.
 * A caller who passes `fields`, including null, overrides that list.
 */
export function defaultDecideRequest(spec: unknown): unknown {
  if (!isRecord(spec)) return spec;
  const explained = spec.explain === "summary" || spec.explain === "full";
  const fields =
    "fields" in spec
      ? spec.fields
      : explained
        ? [...DECIDE_DEFAULTS.fields, ...EXPLAIN_ROW_FIELDS]
        : [...DECIDE_DEFAULTS.fields];
  return {
    ...DECIDE_DEFAULTS,
    ...spec,
    fields,
  };
}
