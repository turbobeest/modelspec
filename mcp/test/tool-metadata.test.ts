// MODEL-642: what a client reads from tools/list. Every tool carries the MCP
// behaviour hints that are true for it, and every argument is described except
// the ones listed below.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { workerFetch } from "../src/index";
import { TOOL_NAMES } from "../src/server";

const ENV: Env = {
  EXPORT_ORIGIN: "https://modelspec.dev",
  RANK_API_ORIGIN: "https://api.modelspec.dev",
  BUILD_COMMIT: "test-commit-sha",
};

function testCtx(): ExecutionContext {
  return {
    waitUntil(promise: Promise<unknown>) {
      void promise;
    },
    passThroughOnException() {},
    props: {},
  };
}

/** Lookups only read ModelSpec's own data. Feedback adds one rating each call. */
const LOOKUP = { readOnlyHint: true, openWorldHint: false };
const EXPECTED_ANNOTATIONS: Record<(typeof TOOL_NAMES)[number], Record<string, unknown>> = {
  rank: { title: "Rank a use-case profile (legacy)", ...LOOKUP },
  model_info: { title: "Model card", ...LOOKUP },
  list_use_cases: { title: "List ranking profiles", ...LOOKUP },
  policy_check: { title: "Check models against a policy", ...LOOKUP },
  decide: { title: "Decide which models fit a job", ...LOOKUP },
  compare_models: { title: "Compare models", ...LOOKUP },
  hardware_fit: { title: "Check hardware fit", ...LOOKUP },
  vocab: { title: "Look up vocabulary", ...LOOKUP },
  feedback: {
    title: "Send feedback",
    readOnlyHint: false,
    destructiveHint: false,
    idempotentHint: false,
    openWorldHint: false,
  },
};

/**
 * Arguments that reach clients without a description. Describing them all does
 * not fit the first-turn budget in tests/test_agent_guide.py (9,800). This list
 * may only shrink, and a new argument must arrive described.
 */
const UNDESCRIBED = [
  "rank.environment", "rank.constraints", "rank.limit",
  "policy_check.policy", "policy_check.require_no_undetermined", "policy_check.models",
  "policy_check.platforms", "policy_check.verdicts", "policy_check.limit", "policy_check.offset",
  "decide.access", "decide.capabilities", "decide.estate", "decide.evidence_for",
  "decide.exclude_benchmarks", "decide.explain", "decide.fields", "decide.limit",
  "decide.optimize", "decide.profile", "decide.router_config", "decide.save_as",
  "decide.snapshot", "decide.spec_version", "decide.task", "decide.task_tokens",
  "decide.task_type", "decide.unknowns", "decide.where",
  "hardware_fit.model", "hardware_fit.sku", "hardware_fit.device_count", "hardware_fit.runtime",
  "hardware_fit.quantisation", "hardware_fit.batch", "hardware_fit.context",
];

type Schema = {
  $ref?: string;
  $defs?: Record<string, Schema>;
  properties?: Record<string, { description?: unknown }>;
};

/** The argument object a client fills in; decide's root is a $ref into $defs. */
function argumentObject(schema: Schema): Schema {
  if (schema.properties !== undefined || schema.$ref === undefined) return schema;
  const name = schema.$ref.replace("#/$defs/", "");
  const target = schema.$defs?.[name];
  if (target === undefined) throw new Error(`unresolved root ${schema.$ref}`);
  return target;
}

describe("tool metadata as a client receives it", () => {
  const originFetch = vi.fn();

  beforeEach(() => {
    originFetch.mockReset();
    vi.stubGlobal("fetch", originFetch);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("annotates every tool and describes every argument not listed", async () => {
    const { Client, StreamableHTTPClientTransport } = await import("@modelcontextprotocol/client");
    const transport = new StreamableHTTPClientTransport(new URL("http://localhost/mcp"), {
      fetch: (input: RequestInfo | URL, init?: RequestInit) => {
        const headers = new Headers(init?.headers);
        headers.set("host", "localhost");
        return workerFetch(new Request(input, { ...init, headers }), ENV, testCtx());
      },
    });
    const client = new Client({ name: "vitest", version: "0" }, { versionNegotiation: { mode: "auto" } });
    await client.connect(transport);
    try {
      const { tools } = await client.listTools();
      expect(tools.map((tool) => tool.name).sort()).toEqual([...TOOL_NAMES].sort());
      const undescribed: string[] = [];
      for (const tool of tools) {
        expect(tool.annotations, tool.name).toEqual(
          EXPECTED_ANNOTATIONS[tool.name as (typeof TOOL_NAMES)[number]],
        );
        const args = argumentObject(tool.inputSchema as Schema).properties ?? {};
        for (const [name, property] of Object.entries(args)) {
          const text = property.description;
          if (typeof text !== "string" || text.trim() === "") undescribed.push(`${tool.name}.${name}`);
        }
      }
      expect(undescribed.sort()).toEqual([...UNDESCRIBED].sort());
    } finally {
      await client.close();
    }
  });
});
