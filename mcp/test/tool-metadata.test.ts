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

/** Credit-debiting, metered and writing calls change the caller's account. */
const CHANGES_ACCOUNT = {
  readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false,
};
const EXPECTED_ANNOTATIONS: Record<(typeof TOOL_NAMES)[number], Record<string, unknown>> = {
  rank: { title: "Rank a use-case profile (legacy)", ...CHANGES_ACCOUNT },
  model_info: { title: "Model card", ...CHANGES_ACCOUNT },
  list_use_cases: { title: "List ranking profiles", readOnlyHint: true, openWorldHint: false },
  policy_check: { title: "Check models against a policy", ...CHANGES_ACCOUNT },
  decide: { title: "Decide which models fit a job", ...CHANGES_ACCOUNT },
  compare_models: { title: "Compare models", ...CHANGES_ACCOUNT },
  hardware_fit: { title: "Check hardware fit", ...CHANGES_ACCOUNT },
  vocab: { title: "Look up vocabulary", ...CHANGES_ACCOUNT },
  feedback: { title: "Send feedback", ...CHANGES_ACCOUNT },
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

/** One argument set each tool accepts, so every handler reaches its origin. */
const CALLS: Record<(typeof TOOL_NAMES)[number], Record<string, unknown>> = {
  rank: { use_case: "coding" },
  model_info: { model_id: "openai/gpt-5-6" },
  list_use_cases: {},
  policy_check: { policy: { licence: { allowed: ["mit"] } } },
  decide: { spec_version: 1, optimize: { maximize: "x" } },
  compare_models: { models: ["a/one", "b/two"] },
  hardware_fit: {},
  vocab: {},
  feedback: { rating: "reliable" },
};

async function rpc(env: Env, method: string, params: Record<string, unknown>): Promise<unknown> {
  const response = await workerFetch(new Request("http://localhost/mcp", {
    method: "POST",
    headers: {
      host: "localhost", "content-type": "application/json",
      accept: "application/json, text/event-stream", authorization: "Bearer test_key",
    },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }),
  }), env, testCtx());
  const text = await response.text();
  const payload = text.trim().startsWith("{") ? text
    : text.split("\n").find((line) => line.startsWith("data:"))?.slice(5);
  if (payload === undefined) throw new Error(`unreadable MCP body: ${text.slice(0, 200)}`);
  return JSON.parse(payload);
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

  it("marks no tool read-only whose call reaches a metered or writing Worker route", async () => {
    // The unmetered route is the auth check (its gate skips limits). Every other
    // Worker route debits credits, counts on a meter or writes feedback.
    const reached = new Map<string, Set<string>>();
    let current = "";
    const record = (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      reached.get(current)?.add(url);
      return Promise.resolve(new Response(JSON.stringify({ authenticated: true }), {
        status: 200, headers: { "content-type": "application/json" },
      }));
    };
    originFetch.mockImplementation(record);
    const annotations = new Map<string, { readOnlyHint?: boolean }>();
    for (const split of [undefined, "true"]) {
      const env: Env = { ...ENV, DATA_SPLIT_ENABLED: split, RANK: { fetch: record } as unknown as Fetcher };
      const listed = await rpc(env, "tools/list", {}) as {
        result: { tools: Array<{ name: string; annotations: { readOnlyHint?: boolean } }> };
      };
      for (const tool of listed.result.tools) annotations.set(tool.name, tool.annotations);
      for (const name of TOOL_NAMES) {
        current = name;
        if (!reached.has(name)) reached.set(name, new Set());
        await rpc(env, "tools/call", { name, arguments: CALLS[name] });
      }
    }
    const api = `${ENV.RANK_API_ORIGIN}/`;
    const changesAccount = (urls: Set<string>) => [...urls].some(
      (url) => url.startsWith(api) && !url.startsWith(`${api}v1/auth-check`),
    );
    for (const name of TOOL_NAMES) {
      const urls = reached.get(name) ?? new Set();
      expect(urls.size, `${name} reached no origin`).toBeGreaterThan(0);
      if (changesAccount(urls)) expect(annotations.get(name)?.readOnlyHint, name).not.toBe(true);
    }
    expect(changesAccount(reached.get("list_use_cases") ?? new Set())).toBe(false);
  });
});
