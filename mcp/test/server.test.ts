import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { isCallToolResult } from "@modelcontextprotocol/server";
import { execFileSync } from "node:child_process";
import { z } from "zod";

import { workerFetch } from "../src/index";
import { modelCardUrl, USER_AGENT } from "../src/origin";
import { AGENT_BYTES, decideReportContent, defaultDecideRequest, fitDecideEnvelope, TOOL_NAMES } from "../src/server";
// Real Worker bodies from the public catalogue (python -m qa.decide_budget).
import budget from "./fixtures/decide-budget.json";

const ENV: Env = {
  EXPORT_ORIGIN: "https://modelspec.dev",
  RANK_API_ORIGIN: "https://api.modelspec.dev",
  BUILD_COMMIT: "test-commit-sha",
};
const STATIC_HEADERS = { authorization: "Bearer issued_live_key" };
const STATIC_ENV: Env = {
  ...ENV,
  RANK: { async fetch(input) {
    expect(String(input)).toBe("https://api.modelspec.dev/v1/auth-check");
    return jsonResponse(200, { authenticated: true });
  } },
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

function parseMcpBody(text: string): unknown {
  const trimmed = text.trim();
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    return JSON.parse(trimmed) as unknown;
  }
  const datas: unknown[] = [];
  for (const line of trimmed.split("\n")) {
    if (!line.startsWith("data:")) continue;
    const payload = line.slice(5).trim();
    if (!payload || payload === "[DONE]") continue;
    datas.push(JSON.parse(payload) as unknown);
  }
  if (datas.length === 1) return datas[0];
  if (datas.length > 1) return datas;
  throw new Error(`unreadable MCP body: ${trimmed.slice(0, 200)}`);
}

async function rpc(
  method: string,
  params: Record<string, unknown>,
  id = 1,
  headers: Record<string, string> = { authorization: "Bearer test_key" },
  env: Env = ENV,
): Promise<{ status: number; payload: Record<string, unknown> }> {
  const response = await workerFetch(
    new Request("http://localhost/mcp", {
      method: "POST",
      headers: {
        "content-type": "application/json",
        accept: "application/json, text/event-stream",
        host: "localhost",
        ...headers,
      },
      body: JSON.stringify({ jsonrpc: "2.0", id, method, params }),
    }),
    env,
    testCtx(),
  );
  const text = await response.text();
  if (!text.trim().startsWith("{") && !text.includes("jsonrpc")) {
    throw new Error(`HTTP ${response.status} unreadable MCP body: ${text.slice(0, 500)}`);
  }
  const parsed = parseMcpBody(text);
  if (typeof parsed === "object" && parsed && "error" in parsed && !("result" in parsed)) {
    throw new Error(`HTTP ${response.status} JSON-RPC error: ${JSON.stringify(parsed)}`);
  }
  if (typeof parsed === "object" && parsed && !("result" in (parsed as object))) {
    throw new Error(`HTTP ${response.status} no result: ${JSON.stringify(parsed).slice(0, 800)}`);
  }
  if (typeof parsed !== "object" || parsed === null) {
    throw new Error(`expected JSON-RPC object, got ${text.slice(0, 200)}`);
  }
  return { status: response.status, payload: parsed as Record<string, unknown> };
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function envelopeFromCall(payload: Record<string, unknown>): {
  origin: string;
  status: number;
  body: unknown;
} {
  const result = payload.result as { content: Array<{ text: string }>; isError?: boolean };
  return JSON.parse(result.content[0].text) as {
    origin: string;
    status: number;
    body: unknown;
  };
}

const recoveryFields = {
  with_estate: { status: "no_feasible", answer: null,
    gap: { same_answer: true, unreachable_models: [], summary: "Neither lineup qualifies." } },
  relax_task_tokens: { condition: "offering.cost_per_task <= 0.01",
    default: { input: 40_000, output: 4_000 }, admits_at: { input: 100, output: 10 },
    message: "Set actual task tokens." },
  excluded_plans: [{ plan: "example-plan", reason: "Not open to new buyers." }],
};

function recoveryDecision(overrides: Record<string, unknown> = {}) {
  const root = new URL("../../", import.meta.url).pathname;
  const output = execFileSync("python3", ["-c", `
import sys
from decision.contract import Decision
print(Decision.model_validate_json(sys.stdin.read()).model_dump_json())
`], { cwd: root, env: { ...process.env, PYTHONPATH: root }, encoding: "utf8",
    input: JSON.stringify({ decision_id: "dec_recovery01", snapshot: "snap_test",
      spec_hash: `sha256:${"0".repeat(64)}`, explain: "full", status: "no_feasible",
      relax: ["offering.cost_per_task <= 0.01"], chart: "x".repeat(20_000),
      ...recoveryFields, ...overrides }) });
  return z.record(z.string(), z.unknown()).parse(JSON.parse(output));
}

function expectDecisionBudget(envelope: ReturnType<typeof fitDecideEnvelope>) {
  const bytes = Buffer.byteLength(JSON.stringify(envelope), "utf8")
    + Buffer.byteLength(decideReportContent(envelope.body).text, "utf8");
  expect(bytes).toBeLessThanOrEqual(16_384);
}

describe("modelspec MCP worker", () => {
  const originFetch = vi.fn();

  beforeEach(() => {
    originFetch.mockReset();
    vi.stubGlobal("fetch", originFetch);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("tools/list returns all nine tools with object input schemas", async () => {
    const listed = await rpc("tools/list", {});
    const result = listed.payload.result as {
      tools: Array<{ name: string; inputSchema: { type?: string } }>;
    };
    expect(result.tools.map((tool) => tool.name).sort()).toEqual(
      [...TOOL_NAMES].sort(),
    );
    expect(result.tools).toHaveLength(9);
    expect(result.tools).toMatchSnapshot();
    for (const tool of result.tools) {
      expect(tool.inputSchema).toBeTruthy();
      expect(tool.inputSchema.type ?? "object").toBe("object");
    }
  });

  it("decide describes compact defaults and stateless drill-down", async () => {
    const listed = await rpc("tools/list", {});
    const result = listed.payload.result as {
      tools: Array<{ name: string; description?: string }>;
    };
    const description = result.tools.find((tool) => tool.name === "decide")?.description;
    expect(description).toContain(
      "MCP decide returns a bounded answer of at most 16 KB, summary included.",
    );
    expect(description).toContain("explanation.fetch");
    expect(description).toContain('With explain unset or "none": explain=none, limit=10');
    expect(description).toContain("contributions and evidence");
    expect(description).toContain("omitted counts removed records");
    expect(description).toContain("including null");
    expect(description).toContain("https://modelspec.dev/agents.md");
    expect(description).not.toContain("explain=summary first");
  });

  it("initialize reports BUILD_COMMIT as serverInfo.version", async () => {
    const { payload } = await rpc("initialize", {
      protocolVersion: "2025-03-26",
      capabilities: {},
      clientInfo: { name: "vitest", version: "0" },
    });
    const result = payload.result as { serverInfo: { name: string; version: string }; instructions: string };
    expect(result.instructions).toContain("https://modelspec.dev/agents.md");
    expect(result.instructions).toContain("Call decide early");
    expect(result.instructions).toContain(
      "MCP decide returns a bounded answer of at most 16 KB, summary included.",
    );
    expect(result.instructions).not.toContain("explain=summary first");
    expect(result.instructions.length / 4).toBeLessThanOrEqual(1000);
    expect(result.serverInfo.name).toBe("modelspec");
    expect(result.serverInfo.version).toBe("test-commit-sha");
  });

  it("rank, policy_check, and decide go through the RANK binding", async () => {
    // Deployed, a same-zone fetch of api.modelspec.dev answered 522; the
    // binding is the path. The envelope still names the public URL.
    const bound = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => jsonResponse(200, { result: [] }));
    const env: Env = { ...ENV, RANK: { fetch: bound } as unknown as Fetcher };
    for (const name of ["rank", "policy_check", "decide"]) {
      const args =
        name === "rank"
          ? { use_case: "coding", limit: 1 }
          : name === "policy_check"
            ? { policy: { origin: { permitted_countries: ["US"] } }, limit: 1 }
            : { spec_version: 1, optimize: { min: "offering.cost_per_task" } };
      const { payload } = await rpc("tools/call", { name, arguments: args }, 1, { authorization: "Bearer test_key" }, env);
      expect(envelopeFromCall(payload).status).toBe(200);
    }
    expect(bound).toHaveBeenCalledTimes(3);
    for (const [, init] of bound.mock.calls) {
      expect(new Headers(init?.headers).get("authorization")).toBe("Bearer test_key");
    }
    expect(bound.mock.calls.map((c) => c[0])).toEqual([
      "https://api.modelspec.dev/v1/rank",
      "https://api.modelspec.dev/v1/policy-check",
      "https://api.modelspec.dev/v1/decide",
    ]);
    expect(originFetch).not.toHaveBeenCalled();
  });

  const decisionTools = [
    { name: "rank", arguments: { use_case: "coding" }, path: "/v1/rank" },
    { name: "policy_check", arguments: { policy: {} }, path: "/v1/policy-check" },
    { name: "decide", arguments: { spec_version: 1, optimize: { min: "offering.cost_per_task" } }, path: "/v1/decide" },
    { name: "vocab", arguments: {}, path: "/v1/vocabulary?section=starter&detail=compact" },
    { name: "model_info", arguments: { model_id: "lab/a" }, path: "/v1/vocabulary?model_id=lab%2Fa" },
  ];

  for (const tool of decisionTools) {
    it.each([undefined, "", "Bearer", "Bearer   ", "Basic test_key", "Bearer\ttest_key"])(
      `${tool.name} refuses absent or malformed credentials (%s) even if the API would answer free`,
      async (authorization) => {
        const bound = vi.fn(async () => jsonResponse(200, { results: [{ model: "free-answer" }] }));
        const env: Env = { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: { fetch: bound } as unknown as Fetcher };
        const headers = authorization === undefined ? {} : { authorization };
        const { payload } = await rpc("tools/call", { name: tool.name, arguments: tool.arguments }, 1, headers, env);
        expect(envelopeFromCall(payload)).toEqual({
          origin: `https://api.modelspec.dev${tool.path}`,
          status: 401,
          body: {
            error: {
              code: "missing_api_key",
              message: "MCP data tools require an API key. Send Authorization: Bearer <key>. Get one at https://modelspec.dev/pricing/.",
              how_to_get_a_key: "https://modelspec.dev/pricing",
              docs: "https://modelspec.dev/docs/api",
            },
            result: [],
          },
        });
        const result = payload.result as { isError?: boolean; content: unknown[] };
        expect(result.isError).toBe(true);
        expect(result.content).toHaveLength(1);
        expect(bound).not.toHaveBeenCalled();
        expect(originFetch).not.toHaveBeenCalled();
      },
    );

    it.each([401, 402, 403])(`${tool.name} passes through the API's %s auth/payment refusal`, async (status) => {
      const body = { error: { code: "upstream_refusal", message: "No decision available" }, result: [] };
      const bound = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => jsonResponse(status, body));
      const env: Env = { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: { fetch: bound } as unknown as Fetcher };
      const { payload } = await rpc("tools/call", { name: tool.name, arguments: tool.arguments }, 1, { authorization: "Bearer presented_key" }, env);
      expect(envelopeFromCall(payload)).toEqual({ origin: `https://api.modelspec.dev${tool.path}`, status, body });
      expect((payload.result as { isError?: boolean }).isError).toBe(true);
      const init = bound.mock.calls[0]?.[1] as RequestInit;
      expect(new Headers(init.headers).get("authorization")).toBe("Bearer presented_key");
    });
  }

  it.each(["true", "false"])("all static data tools require a key with split=%s", async (split) => {
    const bound = vi.fn();
    for (const tool of [
      { name: "vocab", arguments: {} },
      { name: "model_info", arguments: { model_id: "lab/a" } },
      { name: "list_use_cases", arguments: {} },
    ]) {
      const { payload } = await rpc("tools/call", tool, 1, {}, {
        ...ENV, DATA_SPLIT_ENABLED: split, RANK: { fetch: bound },
      });
      expect(envelopeFromCall(payload)).toMatchObject({
        status: 401,
        body: { error: {
          code: "missing_api_key",
          how_to_get_a_key: "https://modelspec.dev/pricing",
          message: expect.stringContaining("https://modelspec.dev/pricing"),
        }},
      });
    }
    expect(bound).not.toHaveBeenCalled();
    expect(originFetch).not.toHaveBeenCalled();
  });

  it.each([undefined, "true", "false", "typo", "", "0"])("requires a key regardless of the legacy MCP setting (%s)", async (setting) => {
    const { payload } = await rpc("tools/call", { name: "rank", arguments: { use_case: "coding" } }, 1, {}, { ...ENV, MCP_REQUIRE_API_KEY: setting });
    expect(envelopeFromCall(payload).status).toBe(401);
    expect(originFetch).not.toHaveBeenCalled();
  });

  it("rank happy path proxies the origin JSON and URL", async () => {
    const originBody = { result: [{ model_id: "deepseek/deepseek-v3-2", score: 1 }] };
    originFetch.mockResolvedValueOnce(jsonResponse(200, originBody));
    const { payload } = await rpc("tools/call", {
      name: "rank",
      arguments: { use_case: "coding", limit: 1 },
    });
    const envelope = envelopeFromCall(payload);
    expect(envelope.origin).toBe("https://api.modelspec.dev/v1/rank");
    expect(envelope.status).toBe(200);
    expect(envelope.body).toEqual(originBody);
    expect(originFetch).toHaveBeenCalledOnce();
    const [url, init] = originFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("https://api.modelspec.dev/v1/rank");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ use_case: "coding", limit: 1 });
    const headers = new Headers(init.headers);
    expect(headers.get("user-agent")).toBe(USER_AGENT);
  });

  it("preserves the real speech coverage refusal, including covered classes and the keyless link", async () => {
    originFetch.mockResolvedValueOnce(jsonResponse(200, budget.speech));
    const { payload } = await rpc("tools/call", {
      name: "decide",
      arguments: budget.speech_request,
    });
    const envelope = envelopeFromCall(payload);
    expect(envelope.status).toBe(200);
    expect(envelope.body).toEqual(budget.speech);
    expect(budget.speech.coverage.kind).toBe("out_of_coverage");
    expect(budget.speech.coverage.requested_classes).toEqual(["transcriber"]);
    expect(budget.speech.coverage.classes.length).toBeGreaterThan(0);
    expect(budget.speech.coverage.url).toBe("https://modelspec.dev/api/coverage.json");
  });

  it("rank error path returns the origin 400", async () => {
    const originBody = { error: { code: "unknown_use_case" } };
    originFetch.mockResolvedValueOnce(jsonResponse(400, originBody));
    const { payload } = await rpc("tools/call", {
      name: "rank",
      arguments: { use_case: "not_a_use_case" },
    });
    const envelope = envelopeFromCall(payload);
    expect(envelope.status).toBe(400);
    expect(envelope.body).toEqual(originBody);
    expect((payload.result as { isError?: boolean }).isError).toBe(true);
  });

  it.each([
    { name: "rank", arguments: {
      use_case: "coding", environment: { hardware: null, hosting: "local", runtime: "ollama" },
      constraints: { open_weights: true, max_cost_per_million_input_tokens: 2,
        price_sensitivity: 0.25, include_rehosts: false }, limit: 1,
    } },
    { name: "policy_check", arguments: { policy: {
      name: "Example", licence: { allowed: ["mit"], prohibited: ["cc-by-nc-4.0"] },
      origin: { permitted_countries: ["US"], prohibited_countries: ["XX"] },
      residency: { required_regions: ["EU", "US"], match: "all" },
      commercial_use: { required: true, accept_restricted: false },
    }, limit: 1 } },
    { name: "rank", arguments: { use_case: "coding", extra: "forwarded" } },
    { name: "policy_check", arguments: { policy: { extra: "forwarded" }, extra: "forwarded" } },
  ])("forwards $name fields without changing the existing outer-object behavior", async params => {
    originFetch.mockResolvedValueOnce(jsonResponse(200, { result: [] }));
    const { payload } = await rpc("tools/call", params);
    expect(envelopeFromCall(payload).status).toBe(200);
    expect(originFetch).toHaveBeenCalledOnce();
    expect(JSON.parse(String(originFetch.mock.calls[0]?.[1]?.body))).toEqual(params.arguments);
  });

  it.each([
    { name: "rank", arguments: { use_case: "coding", environment: { hardware: "example", memory_gb: 8 } } },
    { name: "rank", arguments: { use_case: "coding", constraints: { max_cost_per_million_input_token: 0 } } },
    { name: "policy_check", arguments: { policy: { licence: { allowed: ["mit"], allow: ["apache-2.0"] } } } },
    { name: "policy_check", arguments: { policy: { origin: { permitted_countries: ["US"], prohibited_coutnries: ["US"] } } } },
    { name: "policy_check", arguments: { policy: { residency: { required_regions: ["EU", "US"], match_mode: "all" } } } },
    { name: "policy_check", arguments: { policy: { commercial_use: { required: true, accept_restrictions: false } } } },
  ])("preserves or refuses every nested $name field: $arguments", async (params) => {
    let forwarded: unknown;
    originFetch.mockImplementation(async (_url: unknown, init: RequestInit) => {
      forwarded = JSON.parse(String(init.body));
      const root = new URL("../../", import.meta.url).pathname;
      const output = execFileSync("python3", ["-c", `
import json, sys
from api.worker.src import rank_service, policy_service
request = json.load(sys.stdin)
service = rank_service if request["name"] == "rank" else policy_service
try:
    service.parse_request(request["body"], set())
    result = {"status": 200, "body": {}}
except service.RequestError as exc:
    result = {"status": 400, "body": {"error": {"code": exc.code}}}
json.dump(result, sys.stdout)
`], { cwd: root, env: { ...process.env, PYTHONPATH: root },
        input: JSON.stringify({ name: params.name, body: forwarded }), encoding: "utf8" });
      const answer = z.object({ status: z.number(), body: z.unknown() }).parse(JSON.parse(output));
      return jsonResponse(answer.status, answer.body);
    });
    const { payload } = await rpc("tools/call", params);
    if (originFetch.mock.calls.length > 0) {
      expect(forwarded).toEqual(params.arguments);
      expect(envelopeFromCall(payload)).toMatchObject({
        status: 400, body: { error: { code: "invalid_request" } },
      });
    } else {
      expect(isCallToolResult(payload.result)).toBe(true);
      expect(payload.result).toMatchObject({ isError: true, content: expect.any(Array) });
    }
  });

  it("model_info happy path reads /api/models/<id>.json", async () => {
    const originBody = { card: { identity: { name: "DeepSeek V3.2" } } };
    originFetch.mockResolvedValueOnce(jsonResponse(200, originBody));
    const { payload } = await rpc("tools/call", {
      name: "model_info",
      arguments: { model_id: "deepseek/deepseek-v3-2" },
    }, 1, STATIC_HEADERS, STATIC_ENV);
    const envelope = envelopeFromCall(payload);
    expect(envelope.origin).toBe(
      "https://modelspec.dev/api/models/deepseek/deepseek-v3-2.json",
    );
    expect(envelope.status).toBe(200);
    expect(envelope.body).toEqual(originBody);
  });

  it.each([
    "openai/gpt-5-6", "lab/model.v2_1", "lab-dev/model-2", "123/9b",
  ])("resolves catalogue model ids under the configured model directory: %s", modelId => {
    const located = modelCardUrl("https://exports.invalid/catalogue/", modelId);
    expect(located).toEqual({ origin: `https://exports.invalid/catalogue/api/models/${modelId}.json` });
    if (!("origin" in located)) throw new Error("Expected a model URL");
    expect(new URL(located.origin).pathname).toBe(`/catalogue/api/models/${modelId}.json`);
  });

  describe.each(["true", "false"])("model ids with split=%s", split => {
    it.each([
      "%2e%2e/rank/profiles", "%2E%2E/rank/profiles", "%252e%252e/model",
      "lab/%2e%2e", "lab/%2fmodel", "lab%2fother/model", "lab/%5cmodel",
      "lab/model?other=1", "lab/model#part", "lab/model/other", "lab/model\\other",
      "/lab/model", "../model", "lab/..", "lab/model..old", "lab", "lab/",
      "lab/model\n", " lab/model", "lab/model ", "lab/MODEL", "lab/modél",
    ])("refuses non-catalogue ids before origin I/O: %j", async modelId => {
      const via = { fetch: vi.fn(async () => jsonResponse(200, { authenticated: true })) };
      originFetch.mockResolvedValue(jsonResponse(200, { models: {} }));
      const located = modelCardUrl(ENV.EXPORT_ORIGIN, modelId);
      expect(located).toHaveProperty("error");
      const { payload } = await rpc("tools/call", {
        name: "model_info", arguments: { model_id: modelId },
      }, 1, STATIC_HEADERS, { ...ENV, DATA_SPLIT_ENABLED: split, RANK: via });
      expect(payload.result).toMatchObject({ isError: true });
      expect(originFetch).not.toHaveBeenCalled();
      expect(via.fetch).not.toHaveBeenCalled();
    });
  });

  it("model_info error path returns the origin 404", async () => {
    originFetch.mockResolvedValueOnce(jsonResponse(404, { error: "not found" }));
    const { payload } = await rpc("tools/call", {
      name: "model_info",
      arguments: { model_id: "missing/model" },
    }, 1, STATIC_HEADERS, STATIC_ENV);
    const envelope = envelopeFromCall(payload);
    expect(envelope.status).toBe(404);
    expect((payload.result as { isError?: boolean }).isError).toBe(true);
  });

  it("list_use_cases happy path reads profiles.json", async () => {
    const originBody = { profiles: { coding: {} } };
    originFetch.mockResolvedValueOnce(jsonResponse(200, originBody));
    const { payload } = await rpc("tools/call", {
      name: "list_use_cases",
      arguments: {},
    }, 1, STATIC_HEADERS, STATIC_ENV);
    const envelope = envelopeFromCall(payload);
    expect(envelope.origin).toBe("https://modelspec.dev/api/rank/profiles.json");
    expect(envelope.body).toEqual(originBody);
  });

  it("list_use_cases error path surfaces an unreachable origin", async () => {
    originFetch.mockRejectedValueOnce(new Error("network down"));
    const { payload } = await rpc("tools/call", {
      name: "list_use_cases",
      arguments: {},
    }, 1, STATIC_HEADERS, STATIC_ENV);
    const envelope = envelopeFromCall(payload);
    expect(envelope.origin).toBe("https://modelspec.dev/api/rank/profiles.json");
    expect(envelope.status).toBe(0);
    expect((envelope.body as { error: { code: string } }).error.code).toBe(
      "origin_unreachable",
    );
    expect((payload.result as { isError?: boolean }).isError).toBe(true);
  });

  it("policy_check happy path proxies the origin JSON", async () => {
    const originBody = { result: [{ verdict: "undetermined" }] };
    originFetch.mockResolvedValueOnce(jsonResponse(200, originBody));
    const { payload } = await rpc("tools/call", {
      name: "policy_check",
      arguments: { policy: { origin: { permitted_countries: ["US"] } }, limit: 1 },
    });
    const envelope = envelopeFromCall(payload);
    expect(envelope.origin).toBe("https://api.modelspec.dev/v1/policy-check");
    expect(envelope.status).toBe(200);
    expect(envelope.body).toEqual(originBody);
  });

  it("policy_check error path returns the origin 400", async () => {
    const originBody = { error: { code: "invalid_request" } };
    originFetch.mockResolvedValueOnce(jsonResponse(400, originBody));
    const { payload } = await rpc("tools/call", {
      name: "policy_check",
      arguments: { policy: {} },
    });
    const envelope = envelopeFromCall(payload);
    expect(envelope.status).toBe(400);
    expect(envelope.body).toEqual(originBody);
  });

  it("policy_check forwards a client Authorization header", async () => {
    originFetch.mockResolvedValueOnce(jsonResponse(200, { ok: true }));
    await rpc(
      "tools/call",
      {
        name: "policy_check",
        arguments: { policy: { origin: { permitted_countries: ["US"] } } },
      },
      1,
      { authorization: "Bearer test_key" },
    );
    const init = originFetch.mock.calls[0][1] as RequestInit;
    expect(new Headers(init.headers).get("authorization")).toBe("Bearer test_key");
  });

  it("feedback posts client mcp, forwards the caller address and never a key", async () => {
    const originBody = { status: "not_recorded", recorded: false };
    originFetch.mockResolvedValueOnce(jsonResponse(200, originBody));
    const { payload } = await rpc(
      "tools/call",
      {
        name: "feedback",
        arguments: { rating: "unreliable", decision_id: "dec_3f9a1c2b7d4e", note: "no EU region" },
      },
      1,
      { authorization: "Bearer live_secret", "CF-Connecting-IP": "203.0.113.7" },
    );
    const envelope = envelopeFromCall(payload);
    expect(envelope.origin).toBe("https://api.modelspec.dev/v1/feedback");
    expect(envelope.body).toEqual(originBody);
    const init = originFetch.mock.calls[0][1] as RequestInit;
    const headers = new Headers(init.headers);
    expect(headers.get("authorization")).toBeNull();
    expect(headers.get("x-modelspec-client-ip")).toBe("203.0.113.7");
    expect(JSON.parse(String(init.body))).toEqual({
      rating: "unreliable",
      decision_id: "dec_3f9a1c2b7d4e",
      note: "no EU region",
      client: "mcp",
    });
  });

  it("feedback refuses a rating outside the five before any request", async () => {
    const { payload } = await rpc("tools/call", {
      name: "feedback",
      arguments: { rating: "great" },
    });
    const result = payload.result as { isError?: boolean };
    expect(result.isError).toBe(true);
    expect(originFetch).not.toHaveBeenCalled();
  });

  it.each(["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"])(
    "decide returns the exact user paragraph with annotations on protocol %s", async (protocolVersion) => {
      originFetch.mockResolvedValueOnce(jsonResponse(200, budget.default));
      const { payload } = await rpc("tools/call", { name: "decide", arguments: budget.request }, 1,
        { authorization: "Bearer decide_key", "mcp-protocol-version": protocolVersion });
      const result = payload.result;
      if (!isCallToolResult(result)) throw new Error("expected an MCP tool result");
      expect(result.content).toEqual([
        { type: "text", text: JSON.stringify({ origin: "https://api.modelspec.dev/v1/decide", status: 200, body: budget.default }) },
        { type: "text", text: budget.default.summary_for_user, annotations: { audience: ["user"] } },
      ]);
    },
  );

  it("decide keeps the legacy status text on an earlier protocol without adding annotations", async () => {
    originFetch.mockResolvedValueOnce(jsonResponse(200, {
      status: "answered", answer: null, results: [], may_qualify: [],
      summary_for_user: "ModelSpec has no answer for this request, so it names no pick.",
    }));
    const { payload } = await rpc("tools/call", { name: "decide", arguments: budget.request }, 1,
      { authorization: "Bearer decide_key", "mcp-protocol-version": "2024-10-07" });
    const result = payload.result;
    if (!isCallToolResult(result)) throw new Error("expected an MCP tool result");
    expect(result.content[1]).toEqual({ type: "text", text: "status: answered; top models: none; may qualify: 0" });
  });

  it("decide counts both copies of the paragraph and keeps next_move through oversized origin trimming", async () => {
    const evidence = [{ items: [{ note: "é".repeat(20000) }] }];
    const originBody = {
      ...budget.default,
      results: [{ ...budget.default.results[0], evidence }, ...budget.default.results.slice(1)],
    };
    originFetch.mockResolvedValueOnce(jsonResponse(200, originBody));
    const { payload } = await rpc("tools/call", { name: "decide", arguments: budget.request }, 1,
      { authorization: "Bearer decide_key" });
    const result = payload.result;
    if (!isCallToolResult(result)) throw new Error("expected an MCP tool result");
    expect(result.content).toHaveLength(2);
    expect(result.content[1]).toEqual({ type: "text", text: budget.default.summary_for_user, annotations: { audience: ["user"] } });
    expect(result.content.reduce((total, block) => total + (block.type === "text" ? Buffer.byteLength(block.text, "utf8") : 0), 0)).toBeLessThanOrEqual(AGENT_BYTES);
    expect(envelopeFromCall(payload).body).toMatchObject({
      summary_for_user: budget.default.summary_for_user, next_move: budget.default.next_move,
      must_mention: budget.default.must_mention,
    });
    expect(envelopeFromCall(payload).body).toHaveProperty("explanation.omitted", {
      ...originBody.explanation.omitted,
      results: originBody.results.length - 1,
      may_qualify: originBody.explanation.omitted.may_qualify + originBody.may_qualify.length,
      "results.evidence": evidence.length,
      "results.estimates": originBody.results[0].estimates.length,
    });
  });

  it("decide never adds an annotated summary to an origin error", async () => {
    const body = { error: { code: "missing_api_key", message: "Send a key." }, summary_for_user: "Do not report this as an answer." };
    originFetch.mockResolvedValueOnce(jsonResponse(401, body));
    const { payload } = await rpc("tools/call", { name: "decide", arguments: budget.request }, 1,
      { authorization: "Bearer decide_key" });
    const result = payload.result;
    if (!isCallToolResult(result)) throw new Error("expected an MCP tool result");
    expect(result.isError).toBe(true);
    expect(result.content).toEqual([{ type: "text", text: JSON.stringify({ origin: "https://api.modelspec.dev/v1/decide", status: 401, body }) }]);
  });

  it("decide proxies the spec and summarizes the decision", async () => {
    const originBody = {
      status: "partial",
      results: [
        { offering: { model: "google/gemini-3-7-flash" } },
        { offering: { model: "google/gemini-3-7-flash" } },
        { offering: { model: "openai/gpt-6-sol" } },
      ],
      may_qualify: [{ model: "moonshot/kimi-k3" }],
    };
    originFetch.mockResolvedValueOnce(jsonResponse(200, originBody));
    const spec = {
      spec_version: 1,
      snapshot: "latest",
      exclude_benchmarks: ["swe_bench_pro"],
      where: ["model.context_window >= 200000"],
      optimize: { min: "offering.cost_per_task" },
    };
    const { payload } = await rpc(
      "tools/call",
      { name: "decide", arguments: spec },
      1,
      { authorization: "Bearer decide_key" },
    );
    const envelope = envelopeFromCall(payload);
    expect(envelope).toEqual({
      origin: "https://api.modelspec.dev/v1/decide",
      status: 200,
      body: originBody,
    });
    const result = payload.result as { content: Array<{ text: string }> };
    expect(result.content[1].text).toBe(
      "status: partial; top models: google/gemini-3-7-flash, openai/gpt-6-sol; may qualify: 1",
    );
    const [url, init] = originFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("https://api.modelspec.dev/v1/decide");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual(defaultDecideRequest(spec));
    expect(new Headers(init.headers).get("authorization")).toBe(
      "Bearer decide_key",
    );
  });

  it("decide keeps explicit controls and forwards stateless drill-down", async () => {
    const spec = { spec_version: 1, snapshot: "snap_fixed", optimize: { max: "software_engineering" },
      explain: "summary", limit: 1, fields: ["contributions"], evidence_for: "lab/example" };
    originFetch.mockResolvedValueOnce(jsonResponse(200, { reading: { do_not_claim: ["Keep the tie"] } }));
    const { payload } = await rpc("tools/call", { name: "decide", arguments: spec });
    expect(JSON.parse(String(originFetch.mock.calls[0][1].body))).toEqual(spec);
    expect(envelopeFromCall(payload).body).toEqual({ reading: { do_not_claim: ["Keep the tie"] } });
  });

  it("decide returns the exact annotated paragraph on a real drill-down", async () => {
    // results and may_qualify are empty on a drill-down by design.
    expect(budget.drill_down.results).toEqual([]);
    expect(budget.drill_down.may_qualify).toEqual([]);
    originFetch.mockResolvedValueOnce(jsonResponse(200, budget.drill_down));
    const { payload } = await rpc("tools/call", {
      name: "decide",
      arguments: { ...budget.request, evidence_for: budget.drill_down.model_evidence.model },
    });
    const result = payload.result;
    if (!isCallToolResult(result)) throw new Error("expected an MCP tool result");
    expect(result.content[1]).toEqual({ type: "text", text: budget.drill_down.summary_for_user, annotations: { audience: ["user"] } });
    expect(envelopeFromCall(payload).body).toMatchObject({
      model_evidence: { model: "anthropic/claude-opus-5-5", status: "ranked", rank: 1 },
    });
  });

  it("decide keeps eliminated drill-down status in JSON and annotates the unchanged paragraph", async () => {
    const body = {
      ...budget.drill_down,
      model_evidence: { ...budget.drill_down.model_evidence, model: "lab/b", status: "eliminated", rank: null },
    };
    originFetch.mockResolvedValueOnce(jsonResponse(200, body));
    const { payload } = await rpc("tools/call", {
      name: "decide", arguments: { ...budget.request, evidence_for: "lab/b" },
    });
    const result = payload.result;
    if (!isCallToolResult(result)) throw new Error("expected an MCP tool result");
    expect(result.content[1]).toEqual({ type: "text", text: body.summary_for_user, annotations: { audience: ["user"] } });
    expect(envelopeFromCall(payload).body).toMatchObject({ model_evidence: { model: "lab/b", status: "eliminated", rank: null } });
  });

  it.each([
    ["unset", {}, ["model_rank", "cost_per_task", "estimates", "p_best"]],
    ["none", { explain: "none" }, ["model_rank", "cost_per_task", "estimates", "p_best"]],
    ["summary", { explain: "summary" }, ["model_rank", "cost_per_task", "estimates", "p_best", "contributions", "evidence"]],
    ["full", { explain: "full" }, ["model_rank", "cost_per_task", "estimates", "p_best", "contributions", "evidence"]],
    ["full with fields", { explain: "full", fields: ["contributions"] }, ["contributions"]],
    ["full with null fields", { explain: "full", fields: null }, null],
  ])("decide keeps a bounded projection unless fields is explicit (%s)", async (_, controls, fields) => {
    originFetch.mockResolvedValueOnce(jsonResponse(200, { status: "ok", results: [] }));
    const spec = { spec_version: 1, optimize: { max: "software_engineering" }, ...controls };
    await rpc("tools/call", { name: "decide", arguments: spec });
    const sent = JSON.parse(String(originFetch.mock.calls[0][1].body));
    expect(sent.fields).toEqual(fields);
    expect(sent.limit).toBe(10);
    expect(sent.explain).toBe("explain" in controls ? controls.explain : "none");
  });

  it("decide replaces an over-budget body with a trimmed notice", async () => {
    const pad = "x".repeat(20_000);
    const huge = {
      contract_version: "2.14",
      status: "partial",
      answer: { kind: "tied", members: ["anthropic/claude-opus-5-5", "openai/gpt-6-astra"] },
      warnings: ["thin_evidence"],
      coverage: { kind: "covered" },
      results: [
        { rank: 1, offering: { model: "anthropic/claude-opus-5-5" }, evidence: [pad], warnings: [] },
        { rank: 2, offering: { model: "openai/gpt-6-astra" }, evidence: [pad], warnings: [] },
      ],
      may_qualify: [{ model: "lab/z" }, { model: "lab/y" }],
    };
    originFetch.mockResolvedValueOnce(jsonResponse(200, huge));
    const { payload } = await rpc("tools/call", {
      name: "decide",
      arguments: {
        spec_version: 1,
        optimize: { max: "software_engineering" },
        explain: "full",
        fields: null,
      },
    });
    const result = payload.result as { content: Array<{ text: string }> };
    const textBytes = result.content.reduce((sum, block) => sum + Buffer.byteLength(block.text, "utf8"), 0);
    expect(textBytes).toBeLessThanOrEqual(16_384);
    const envelope = JSON.parse(result.content[0].text) as {
      body: {
        answer: { members: string[] };
        status: string;
        warnings: string[];
        coverage: { kind: string };
        explanation: { omitted: Record<string, number>; fetch: string };
        results: Array<{ offering: { model: string } }>;
      };
    };
    expect(envelope.body.status).toBe("partial");
    expect(envelope.body.answer.members).toEqual(huge.answer.members);
    expect(envelope.body.warnings).toEqual(huge.warnings);
    expect(envelope.body.coverage).toEqual(huge.coverage);
    expect(envelope.body.results).toHaveLength(1);
    expect(envelope.body.results[0].offering.model).toBe("anthropic/claude-opus-5-5");
    expect(envelope.body.explanation.omitted.results).toBeGreaterThan(0);
    expect(envelope.body.explanation.fetch).toContain("evidence_for: anthropic/claude-opus-5-5");
    expect(envelope.body.explanation.fetch).toContain("POST /v1/decide without fields");
    expect(result.content[1].text).toContain("anthropic/claude-opus-5-5");
    expect(result.content[1].text).not.toContain("top models: none");
  });

  it("decide retains estate and recovery fields when the bounded notice has room", async () => {
    const body = recoveryDecision();
    originFetch.mockResolvedValueOnce(jsonResponse(200, body));
    const { payload } = await rpc("tools/call", { name: "decide", arguments: {
      spec_version: 1, optimize: { min: "offering.cost_per_task" }, fields: null,
    } });
    const envelope = envelopeFromCall(payload);
    const fitted = z.record(z.string(), z.unknown()).parse(envelope.body);
    for (const field of ["with_estate", "relax_task_tokens", "excluded_plans"]) {
      expect(fitted[field]).toEqual(body[field]);
    }
    expect(fitted.status).toBe("no_feasible");
    expect(fitted.answer).toBeNull();
    expectDecisionBudget(envelope);
    const result = payload.result;
    if (!isCallToolResult(result)) throw new Error("Expected a tool result");
    expect(result.content.reduce((bytes, item) => bytes + (item.type === "text" ? Buffer.byteLength(item.text) : 0), 0))
      .toBeLessThanOrEqual(16_384);
  });

  it.each(["with_estate", "relax_task_tokens"])("counts a whole oversized recovery section: %s", field => {
    const pad = "🦦".repeat(6_000);
    const body = recoveryDecision(field === "with_estate"
      ? { with_estate: { ...recoveryFields.with_estate, gap: { ...recoveryFields.with_estate.gap, summary: pad } } }
      : { relax_task_tokens: { ...recoveryFields.relax_task_tokens, message: pad } });
    const before = JSON.stringify(body);
    const envelope = fitDecideEnvelope({ origin: "https://api.modelspec.dev/v1/decide", status: 200, body });
    const fitted = z.object({ explanation: z.object({ omitted: z.record(z.string(), z.number()) }) })
      .passthrough().parse(envelope.body);
    expect(fitted).not.toHaveProperty(field);
    expect(fitted.explanation.omitted[field]).toBe(1);
    expectDecisionBudget(envelope);
    expect(JSON.stringify(body)).toBe(before);
  });

  it("counts only whole excluded-plan records removed from an oversized recovery notice", () => {
    const exclusions = [
      { plan: "first", reason: "Not open to new buyers." },
      { plan: "second", reason: "🦦".repeat(3_000) },
      { plan: "third", reason: "🦦".repeat(3_000) },
    ];
    const body = recoveryDecision({ excluded_plans: exclusions });
    const before = JSON.stringify(body);
    const envelope = fitDecideEnvelope({ origin: "https://api.modelspec.dev/v1/decide", status: 200, body });
    expect(envelope.body).toMatchObject({
      excluded_plans: exclusions.slice(0, 2),
      with_estate: body.with_estate,
      relax_task_tokens: body.relax_task_tokens,
      explanation: { omitted: { excluded_plans: 1 } },
    });
    expectDecisionBudget(envelope);
    expect(JSON.stringify(body)).toBe(before);
  });

  it("counts every excluded-plan record when none fits the recovery notice", () => {
    const body = recoveryDecision({ excluded_plans: [{ plan: "huge", reason: "x".repeat(20_000) }] });
    const envelope = fitDecideEnvelope({ origin: "https://api.modelspec.dev/v1/decide", status: 200, body });
    expect(envelope.body).toMatchObject({ excluded_plans: [], explanation: { omitted: { excluded_plans: 1 } } });
    expectDecisionBudget(envelope);
  });

  it("keeps optional recovery fields absent when the complete decision omits them", () => {
    const body = recoveryDecision({ with_estate: null, relax_task_tokens: null, excluded_plans: [] });
    const envelope = fitDecideEnvelope({ origin: "https://api.modelspec.dev/v1/decide", status: 200, body });
    for (const field of ["with_estate", "relax_task_tokens", "excluded_plans"]) {
      expect(body).not.toHaveProperty(field);
      expect(envelope.body).not.toHaveProperty(field);
    }
    expectDecisionBudget(envelope);
  });

  it("decide passes member_evidence through when the body is inside the budget", async () => {
    const body = {
      representation: "bounded",
      bounded_version: "1.1",
      projects_contract: "2.14",
      status: "answered",
      answer: { kind: "tied", members: ["lab/a", "lab/b"] },
      warnings: [],
      results: [{ rank: 1, model: "lab/a", offering: { model: "lab/a" }, warnings: [], evidence: [] }],
      may_qualify: [],
      member_evidence: [
        {
          model: "lab/a",
          evidence: [{
            domain: "software_engineering",
            items: [{ record_id: "lab/a#swe_bench_pro#70", benchmark: "swe_bench_pro", value: 70 }],
          }],
          omitted_items: 1,
        },
        { model: "lab/b", evidence: [], omitted_items: 0 },
      ],
      explanation: {
        not_applied: [],
        omitted: {},
        note: "Projected rows are incomplete; omissions are not eliminations or absent evidence.",
      },
    };
    originFetch.mockResolvedValueOnce(jsonResponse(200, body));
    const { payload } = await rpc("tools/call", {
      name: "decide",
      arguments: { spec_version: 1, optimize: { max: "software_engineering" }, explain: "summary" },
    });
    const result = payload.result as { content: Array<{ text: string }> };
    const envelope = JSON.parse(result.content[0].text) as { body: typeof body };
    expect(envelope.body.member_evidence).toEqual(body.member_evidence);
    expect(envelope.body.bounded_version).toBe("1.1");
    expect(result.content[1].text).toBe("status: answered; top models: lab/a; may qualify: 0");
  });

  it("decide drops member_evidence before it shortens answer.members", () => {
    const members = Array.from({ length: 12 }, (_, index) => `lab/model-${index}`);
    const pad = "e".repeat(1_500);
    const memberEvidence = members.map((model) => ({
      model,
      evidence: [{
        domain: "software_engineering",
        items: [{ record_id: `${model}#swe`, benchmark: "swe_bench_pro", value: 70, note: pad }],
      }],
      omitted_items: 0,
    }));
    const fitted = fitDecideEnvelope({
      origin: "https://api.modelspec.dev/v1/decide",
      status: 200,
      body: {
        representation: "bounded",
        bounded_version: "1.1",
        projects_contract: "2.14",
        status: "answered",
        answer: { kind: "tied", members },
        warnings: [],
        results: [{ rank: 1, model: members[0], offering: { model: members[0] }, warnings: [] }],
        may_qualify: [],
        member_evidence: memberEvidence,
        explanation: {
          not_applied: [],
          omitted: {},
          note: "Projected rows are incomplete; omissions are not eliminations or absent evidence.",
        },
      },
    });
    const packed = JSON.stringify(fitted);
    expect(Buffer.byteLength(packed, "utf8")).toBeLessThanOrEqual(AGENT_BYTES);
    expect(packed).not.toContain(pad);
    const parsed: unknown = JSON.parse(packed);
    if (typeof parsed !== "object" || parsed === null || !("body" in parsed)) {
      throw new Error("fitted envelope has no body");
    }
    const body: unknown = parsed.body;
    if (typeof body !== "object" || body === null) throw new Error("fitted body is empty");
    expect("member_evidence" in body).toBe(false);
    expect("answer" in body && body.answer).toMatchObject({ kind: "tied", members });
    expect("explanation" in body && body.explanation).toMatchObject({
      omitted: { member_evidence: members.length },
    });
  });

  it("decide keeps a drill-down summary when the evidence body is over budget", async () => {
    const pad = "x".repeat(20_000);
    const huge = {
      status: "partial",
      answer: { kind: "separated", members: ["lab/a"], leader: "lab/a" },
      results: [],
      may_qualify: [],
      model_evidence: {
        model: "lab/a",
        status: "ranked",
        rank: 1,
        offering: { model: "lab/a" },
        evidence: [{ items: [{ source: pad }] }],
        contributions: [{ dimension: "software_engineering" }],
      },
    };
    originFetch.mockResolvedValueOnce(jsonResponse(200, huge));
    const { payload } = await rpc("tools/call", {
      name: "decide",
      arguments: { spec_version: 1, optimize: { max: "software_engineering" }, evidence_for: "lab/a" },
    });
    const result = payload.result as { content: Array<{ text: string }> };
    const textBytes = result.content.reduce((sum, block) => sum + Buffer.byteLength(block.text, "utf8"), 0);
    expect(textBytes).toBeLessThanOrEqual(16_384);
    expect(result.content[1].text).toContain("evidence for: lab/a (ranked, rank 1)");
    expect(result.content[1].text).not.toContain("top models: none");
    const envelope = JSON.parse(result.content[0].text) as {
      body: { explanation: { omitted: Record<string, number>; fetch: string } };
    };
    expect(Object.keys(envelope.body.explanation.omitted).length).toBeGreaterThan(0);
    expect(envelope.body.explanation.fetch).toContain("evidence_for: lab/a");
  });

  it("decide strips a copied reading instead of returning the raw body", async () => {
    const pad = "y".repeat(30_000);
    const huge = {
      status: "partial",
      answer: { kind: "separated", members: ["lab/a"], leader: "lab/a" },
      warnings: ["thin_evidence"],
      coverage: { kind: "covered" },
      reading: { do_not_claim: [pad] },
      results: [{ rank: 1, offering: { model: "lab/a", provider: "lab" }, warnings: [], evidence: [pad] }],
      may_qualify: [{ model: "lab/z" }],
    };
    originFetch.mockResolvedValueOnce(jsonResponse(200, huge));
    const { payload } = await rpc("tools/call", {
      name: "decide",
      arguments: { spec_version: 1, optimize: { max: "software_engineering" }, fields: null },
    });
    const result = payload.result as { content: Array<{ text: string }> };
    const text = result.content.map((block) => block.text).join("\n");
    const textBytes = result.content.reduce((sum, block) => sum + Buffer.byteLength(block.text, "utf8"), 0);
    expect(textBytes).toBeLessThanOrEqual(16_384);
    expect(text).not.toContain(pad);
    const envelope = JSON.parse(result.content[0].text) as {
      body: { status: string; answer: { members: string[] }; explanation: { fetch: string; omitted: Record<string, number> } };
    };
    expect(envelope.body.status).toBe("partial");
    expect(envelope.body.answer.members).toEqual(["lab/a"]);
    expect(envelope.body.explanation.fetch).toContain("POST /v1/decide without fields");
    expect(envelope.body.explanation.omitted.reading).toBeGreaterThan(0);
  });

  it("decide replaces an over-budget error without its raw text", () => {
    const pad = "SECRET".repeat(8_000);
    const fitted = fitDecideEnvelope({
      origin: "https://api.modelspec.dev/v1/decide",
      status: 400,
      body: { error: { code: pad, message: pad } },
    });
    const packed = JSON.stringify(fitted);
    expect(Buffer.byteLength(packed, "utf8")).toBeLessThanOrEqual(AGENT_BYTES);
    expect(packed).not.toContain(pad);
    expect(JSON.stringify(fitted.body)).toContain("POST /v1/decide without fields");
  });

  it("decide returns an upstream invalid_spec error with its code and message", async () => {
    const originBody = {
      error: {
        code: "invalid_spec", message: "where[0] names an unknown facet",
        recovery: [{
          path: "where[0]", accepted_shape: "a valid facet ID",
          example: { spec_version: 1, optimize: { max: "model.context_window" } },
          guidance: "Read vocab section=starter", nearest_facet_ids: ["model.context_window"],
        }],
        recovery_omitted: 0,
      },
    };
    originFetch.mockResolvedValueOnce(jsonResponse(400, originBody));
    const { payload } = await rpc("tools/call", {
      name: "decide",
      arguments: { spec_version: 1, optimize: { min: "not_a_facet" } },
    });
    const envelope = envelopeFromCall(payload);
    expect(envelope.status).toBe(400);
    expect(envelope.body).toEqual(originBody);
    expect((payload.result as { isError?: boolean }).isError).toBe(true);
  });

  it("decide returns an out-of-vocabulary value issue with its allowed values (MODEL-318)", async () => {
    const originBody = {
      error: {
        code: "invalid_spec", message: "the request body is not a valid decision spec",
        issues: [{
          path: "where[0]", condition: "model.weights_openness = proprietary",
          field: "model.weights_openness",
          reason: "'proprietary' is not a registered value of model.weights_openness",
          value: "proprietary", value_type: "enum",
          allowed_values: ["closed_weights", "open_weights"],
          next: "https://api.modelspec.dev/v1/vocabulary?section=facets&id=model.weights_openness",
        }],
      },
    };
    originFetch.mockResolvedValueOnce(jsonResponse(400, originBody));
    const { payload } = await rpc("tools/call", {
      name: "decide",
      arguments: {
        spec_version: 1, where: ["model.weights_openness = proprietary"],
        optimize: { max: "model.context_window" },
      },
    });
    const envelope = envelopeFromCall(payload);
    expect(envelope.status).toBe(400);
    expect(envelope.body).toEqual(originBody);
    expect((payload.result as { isError?: boolean }).isError).toBe(true);
  });

  it.each([
    { where: {} },
    { capabilities: [] },
    { optimize: "lowest price" },
  ])("decide forwards malformed input for Worker recovery: %j", async (invalid) => {
    const arguments_ = { spec_version: 1, optimize: { max: "model.context_window" }, ...invalid };
    const originBody = {
      contract_version: "2.12", endpoint: "decide", snapshot: "snap_test",
      error: {
        code: "invalid_spec", message: "the request body is not a valid decision spec",
        issues: [{ path: Object.keys(invalid)[0], reason: "wrong shape" }],
        recovery: [{
          path: Object.keys(invalid)[0], accepted_shape: "structured Spec field",
          example: { spec_version: 1, optimize: { max: "model.context_window" } },
          guidance: "Read vocab section=starter", nearest_facet_ids: [],
        }],
        recovery_omitted: 0,
      },
    };
    originFetch.mockResolvedValueOnce(jsonResponse(400, originBody));
    const { payload } = await rpc("tools/call", { name: "decide", arguments: arguments_ });
    expect(envelopeFromCall(payload).body).toEqual(originBody);
    expect((payload.result as { isError?: boolean }).isError).toBe(true);
    const [url, init] = originFetch.mock.calls[0];
    expect(url).toBe("https://api.modelspec.dev/v1/decide");
    expect(JSON.parse(String(init.body))).toEqual(defaultDecideRequest(arguments_));
  });

  it("vocab defaults to starter facets from template specs", async () => {
    const vocabulary = {
      facets: [{ id: "model.context_window" }],
      task_types: ["new_feature"],
      templates: [{ spec: { where: ["model.context_window >= 32000"] } }],
    };
    originFetch.mockResolvedValueOnce(jsonResponse(200, vocabulary));
    const { payload } = await rpc("tools/call", {
      name: "vocab",
      arguments: {},
    }, 1, STATIC_HEADERS, STATIC_ENV);
    const envelope = envelopeFromCall(payload);
    expect(envelope.origin).toBe(
      "https://modelspec.dev/api/decision/vocabulary.json",
    );
    expect(envelope.body).toEqual({ starter: vocabulary.facets,
      spec: { spec_version: 1, optimize: { min: "offering.cost_per_task" } },
      next: "next: call decide with this; refine from reading" });
  });

  it("vocab returns only the requested section", async () => {
    const facets = [{ id: "model.context_window" }];
    originFetch.mockResolvedValueOnce(
      jsonResponse(200, { facets, task_types: ["new_feature"] }),
    );
    const { payload } = await rpc("tools/call", {
      name: "vocab",
      arguments: { section: "facets" },
    }, 1, STATIC_HEADERS, STATIC_ENV);
    expect(envelopeFromCall(payload).body).toEqual({ facets,
      next: "next: call decide using these ids; refine from reading" });
  });
});

describe("private display vocabulary", () => {
  it("vocab and model_info use the trimmed Worker response without sentinel facts", async () => {
    const vocabulary = { facets: [], domains: [], templates: [], models: { "lab/model247-private-sentinel-8675309": { display_name: "model247-private-sentinel-8675309" } }, estate: { plans: [{ id: "plan", name: "Plan" }] } };
    const forbidden = ["8675.309123", "50.1234567"];
    // This active model must exist in the response: a missing-model refusal
    // would make the assertions pass without exercising model_info.
    const untrimmed = { ...vocabulary, models: { "lab/model247-private-sentinel-8675309": {
      display_name: "model247-private-sentinel-8675309", price: 8675.309123, score: 50.1234567,
    } } };
    for (const value of forbidden) expect(JSON.stringify(untrimmed)).toContain(value);
    const via = { fetch: vi.fn().mockImplementation(async () => jsonResponse(200, vocabulary)) };
    const env = { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: via };
    for (const [name, args] of [["vocab", { section: "models", detail: "full" }], ["model_info", { model_id: "lab/model247-private-sentinel-8675309" }]] as const) {
      via.fetch.mockImplementationOnce(async () => jsonResponse(200, untrimmed));
      const control = await rpc("tools/call", { name, arguments: args }, 1, { authorization: "Bearer test_key", "CF-Connecting-IP": "203.0.113.9" }, env);
      for (const value of forbidden) expect(JSON.stringify(envelopeFromCall(control.payload).body)).toContain(value);
      const { payload } = await rpc("tools/call", { name, arguments: args }, 1, { authorization: "Bearer test_key", "CF-Connecting-IP": "203.0.113.9" }, env);
      const envelope = envelopeFromCall(payload);
      expect(envelope.status).toBe(200);
      expect(envelope.origin).toBe(
        name === "vocab"
          ? "https://api.modelspec.dev/v1/vocabulary?section=models&detail=full"
          : "https://api.modelspec.dev/v1/vocabulary?model_id=lab%2Fmodel247-private-sentinel-8675309",
      );
      expect(JSON.stringify(envelope.body)).toContain("model247-private-sentinel-8675309");
      for (const value of forbidden) expect(JSON.stringify(envelope.body)).not.toContain(value);
    }
    expect(via.fetch).toHaveBeenCalledTimes(4);
    for (const [, init] of via.fetch.mock.calls) {
      expect(new Headers(init?.headers).get("authorization")).toBe("Bearer test_key");
    }
  });

  it("model_info in split mode sends ?model_id=<id> and returns only the single model record", async () => {
    const via = {
      fetch: vi.fn(async () => jsonResponse(200, {
        models: { "openai/gpt-5-6": { display_name: "GPT-5.6" } },
      })),
    };
    const env: Env = { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: via as unknown as Fetcher };
    const { payload } = await rpc(
      "tools/call",
      { name: "model_info", arguments: { model_id: "openai/gpt-5-6" } },
      1,
      { authorization: "Bearer test_key" },
      env,
    );
    const envelope = envelopeFromCall(payload);
    expect(envelope).toEqual({
      origin: "https://api.modelspec.dev/v1/vocabulary?model_id=openai%2Fgpt-5-6",
      status: 200,
      body: { display_name: "GPT-5.6" },
    });
    expect(via.fetch).toHaveBeenCalledTimes(1);
    expect(via.fetch.mock.calls[0]?.[0]).toBe(
      "https://api.modelspec.dev/v1/vocabulary?model_id=openai%2Fgpt-5-6",
    );
  });

  it("model_info in split mode returns null for an unknown model and rejects invalid model_id before origin", async () => {
    const via = {
      fetch: vi.fn(async () => jsonResponse(200, { models: {} })),
    };
    const env: Env = { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: via as unknown as Fetcher };
    const unknown = await rpc(
      "tools/call",
      { name: "model_info", arguments: { model_id: "openai/does-not-exist" } },
      1,
      { authorization: "Bearer test_key" },
      env,
    );
    expect(envelopeFromCall(unknown.payload)).toEqual({
      origin: "https://api.modelspec.dev/v1/vocabulary?model_id=openai%2Fdoes-not-exist",
      status: 200,
      body: null,
    });
    expect(via.fetch).toHaveBeenCalledTimes(1);

    for (const badId of ["not-a-model", "../etc/passwd", "OpenAI/gpt-5-6", "openai/gpt-5-6/extra", ""]) {
      const invalid = await rpc(
        "tools/call",
        { name: "model_info", arguments: { model_id: badId } },
        1,
        { authorization: "Bearer test_key" },
        env,
      );
      const result = invalid.payload.result as { isError?: boolean; content: Array<{ text: string }> };
      expect(result.isError).toBe(true);
      expect(result.content[0]?.text).toContain("model_id must be a catalogue id");
    }
    expect(via.fetch).toHaveBeenCalledTimes(1);
  });
});

describe("compact HTTP vocabulary requests", () => {
  it("returns identical scoped lookup envelopes from the Worker and the export", async () => {
    const vocabulary = { domains: [{ id: "chat_preference", name: "Chat and preference" }] };
    for (const [search, selected] of [
      ["chat", { domains: vocabulary.domains,
        matches: [{ section: "domains", id: "chat_preference", label: "Chat and preference", matched: "id" }],
        total: 1, searched: ["domains"], next: "next: call decide using these ids; refine from reading" }],
      ["zzzqqq", { domains: [], matches: [], total: 0, searched: ["domains"], suggestions: [],
        message: 'No vocabulary entry matches "zzzqqq" in the id, label, definition or values of domains; closest ids: none.',
        next: "next: retry vocab with one of the suggestions" }],
    ] satisfies [string, object][]) {
      const body = { facets: [], templates: [], models: {}, estate: {}, ...selected };
      const via = { fetch: vi.fn().mockResolvedValue(jsonResponse(200, body)) };
      const split = await rpc("tools/call", { name: "vocab", arguments: { section: "domains", search } }, 1,
        { authorization: "Bearer test_key" }, { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: via });
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse(200, vocabulary)));
      try {
        const exported = await rpc("tools/call", { name: "vocab", arguments: { section: "domains", search } }, 1, STATIC_HEADERS, STATIC_ENV);
        expect(envelopeFromCall(split.payload).body).toEqual(body);
        expect(envelopeFromCall(exported.payload).body).toEqual(body);
      } finally {
        vi.unstubAllGlobals();
      }
    }
  });

  it("passes cross-section rows and lookup metadata through from the Worker", async () => {
    const hits = {
      starter: [], facets: [{ id: "offering.price.input", label: "Input price" }],
      domains: [{ id: "price_domain", name: "Price" }], templates: [], models: {}, estate: {},
      providers: { price_provider: "Price provider" },
      matches: [{ section: "facets", id: "offering.price.input", label: "Input price", matched: "id" }],
      total: 3, searched: ["facets", "domains", "providers"],
      next: "next: call decide using these ids; refine from reading",
      spec: { spec_version: 1, optimize: { min: "offering.cost_per_task" } },
    };
    const miss = { starter: [], facets: [], domains: [], templates: [], models: {}, estate: {},
      matches: [], total: 0, searched: ["facets", "domains", "providers"],
      suggestions: [{ section: "facets", id: "offering.price.input" }], message: "No entry matches pirce.",
      next: "next: retry vocab with one of the suggestions", spec: hits.spec,
    };
    for (const [search, body] of [["price", hits], ["pirce", miss]] satisfies [string, object][]) {
      const via = { fetch: vi.fn().mockResolvedValue(jsonResponse(200, body)) };
      const { payload } = await rpc("tools/call", { name: "vocab", arguments: { search } }, 1,
        { authorization: "Bearer test_key" }, { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: via });
      expect(envelopeFromCall(payload).body).toMatchObject(body);
      expect(payload.result).toMatchObject({ content: expect.arrayContaining([{ type: "text", text: body.next }]) });
    }
  });

  it("forwards the lookup options through the service binding and selects its section", async () => {
    const rows = [{ id: "model.context_window", operators: [">="] }];
    const via = { fetch: vi.fn().mockResolvedValue(jsonResponse(200, { facets: rows })) };
    const { payload } = await rpc("tools/call", {
      name: "vocab",
      arguments: { section: "facets", search: "CONTEXT", id: "model.context_window", ids: ["missing"], offset: 1, limit: 2 },
    }, 1, { authorization: "Bearer test_key", "CF-Connecting-IP": "203.0.113.9" }, { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: via });
    const envelope = envelopeFromCall(payload);
    expect(envelope.body).toEqual({ facets: rows,
      next: "next: call decide using these ids; refine from reading" });
    const url = new URL(envelope.origin);
    expect(Object.fromEntries(url.searchParams)).toEqual({ section: "facets", detail: "compact", search: "CONTEXT", id: "model.context_window", ids: "missing", offset: "1", limit: "2" });
    const [, init] = via.fetch.mock.calls[0];
    expect(new Headers(init.headers).get("authorization")).toBe("Bearer test_key");
    expect(new Headers(init.headers).get("CF-Connecting-IP")).toBe("203.0.113.9");
  });

  it("defaults the HTTP lookup to starter and compact", async () => {
    const via = { fetch: vi.fn().mockResolvedValue(jsonResponse(200, { starter: [] })) };
    const { payload } = await rpc("tools/call", { name: "vocab", arguments: {} }, 1, { authorization: "Bearer test_key" }, { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: via });
    expect(envelopeFromCall(payload).origin).toBe("https://api.modelspec.dev/v1/vocabulary?section=starter&detail=compact");
    expect(envelopeFromCall(payload).body).toEqual({ starter: [],
      spec: { spec_version: 1, optimize: { min: "offering.cost_per_task" } },
      next: "next: call decide with this; refine from reading" });
  });
});

describe("vocabulary rollout", () => {
  it("compacts a legacy Worker response that ignores the query parameters", async () => {
    const via = { fetch: vi.fn().mockResolvedValue(jsonResponse(200, {
      vocabulary_version: 1,
      facets: [{ id: "model.context_window", label: "Context", definition: "Token window. More details.", value_type: "number", operators: [">="], has_data: true }],
      templates: [{ spec: { where: ["model.context_window >= 32000"] } }],
    })) };
    const { payload } = await rpc("tools/call", { name: "vocab", arguments: {} }, 1, { authorization: "Bearer test_key" }, { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: via });
    expect(envelopeFromCall(payload).body).toEqual({ starter: [{ id: "model.context_window", label: "Context", definition: "Token window.", value_type: "number" }],
      spec: { spec_version: 1, optimize: { min: "offering.cost_per_task" } },
      next: "next: call decide with this; refine from reading" });
  });
});
