import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { z } from "zod";

import { workerFetch } from "../src/index";

const ENV: Env = {
  EXPORT_ORIGIN: "https://modelspec.dev",
  RANK_API_ORIGIN: "https://api.modelspec.dev",
  BUILD_COMMIT: "model-403-test-commit",
};
const context: ExecutionContext = {
  waitUntil(promise) { void promise; },
  passThroughOnException() {},
  props: {},
};
const toolResult = z.object({ result: z.object({
  content: z.array(z.object({ type: z.literal("text"), text: z.string() })).min(1),
  isError: z.boolean().optional(),
}) });
const envelope = z.object({ status: z.number(), body: z.unknown() });
const tool = z.object({
  name: z.string(), description: z.string(), inputSchema: z.record(z.string(), z.unknown()),
  // MODEL-642: kept in the parse, so the card's annotations are compared with tools/list.
  annotations: z.object({ title: z.string(), readOnlyHint: z.boolean(), openWorldHint: z.boolean() })
    .catchall(z.unknown()),
});
const serverInfo = z.object({ name: z.string(), version: z.string() });
const initializeParams = {
  protocolVersion: "2025-03-26", capabilities: {},
  clientInfo: { name: "model-403-test", version: "1" },
};
const rankCall = { name: "rank", arguments: { use_case: "coding" } };
const dataCalls = [
  rankCall,
  { name: "model_info", arguments: { model_id: "lab/model" } },
  { name: "list_use_cases", arguments: {} },
  { name: "policy_check", arguments: { policy: {} } },
  { name: "decide", arguments: { spec_version: 1, optimize: { min: "offering.cost_per_task" } } },
  { name: "compare_models", arguments: { models: ["lab/one", "lab/two"] } },
  { name: "hardware_fit", arguments: {} },
  { name: "vocab", arguments: {} },
];

async function rpc({
  method = "tools/call", params = rankCall, headers = {}, env = ENV, path = "/mcp",
}: {
  method?: string; params?: unknown; headers?: Record<string, string>; env?: Env; path?: string;
} = {}) {
  const response = await workerFetch(new Request(`http://localhost${path}`, {
    method: "POST",
    headers: { host: "localhost", "content-type": "application/json", accept: "application/json, text/event-stream", ...headers },
    body: JSON.stringify({ jsonrpc: "2.0", id: 403, method, params }),
  }), env, context);
  const text = await response.text();
  const json = text.trim().startsWith("{") ? text : text.split("\n")
    .find(line => line.startsWith("data:"))?.slice(5);
  if (json === undefined) throw new Error(`No JSON-RPC response at HTTP ${response.status}`);
  const payload: unknown = JSON.parse(json);
  return { response, payload, text };
}

function readEnvelope(payload: unknown) {
  const result = toolResult.parse(payload).result;
  const first = result.content[0];
  if (first === undefined) throw new Error("No tool content");
  return { result, value: envelope.parse(JSON.parse(first.text)) };
}

describe("MCP API-key headers and discovery", () => {
  const originFetch = vi.fn<typeof fetch>();
  const via = { fetch: vi.fn<typeof fetch>() };

  beforeEach(() => {
    originFetch.mockReset().mockImplementation(async () => Response.json({ result: [] }));
    via.fetch.mockReset().mockImplementation(async () => Response.json({ result: [] }));
    vi.stubGlobal("fetch", originFetch);
  });
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it.each([
    { label: "x-api-key alone", headers: { "x-api-key": "alias_test_secret" } },
    { label: "Bearer alone", headers: { authorization: "Bearer alias_test_secret" } },
    { label: "agreeing headers", headers: { authorization: "Bearer alias_test_secret", "x-api-key": "alias_test_secret" } },
    { label: "case-insensitive header and scheme", headers: { Authorization: "bEaReR alias_test_secret", "X-API-Key": "alias_test_secret" } },
  ])("$label succeeds and sends only normalized Bearer to the origin", async ({ headers }) => {
    for (const path of ["/mcp", "/mcp/"]) {
      const { response, payload } = await rpc({ headers, path, env: { ...ENV, RANK: via } });
      expect(response.status).toBe(200);
      expect(readEnvelope(payload).value.status).toBe(200);
    }
    expect(via.fetch).toHaveBeenCalledTimes(2);
    for (const [, init] of via.fetch.mock.calls) {
      const forwarded = new Headers(init?.headers);
      expect(forwarded.get("authorization")).toBe("Bearer alias_test_secret");
      expect(forwarded.has("x-api-key")).toBe(false);
    }
    expect(originFetch).not.toHaveBeenCalled();
  });

  it.each([
    { authorization: "Bearer bearer_secret", "x-api-key": "alias_secret" },
    { authorization: "Basic bearer_secret", "x-api-key": "alias_secret" },
    { authorization: "", "x-api-key": "alias_secret" },
    { authorization: "Bearer bearer_secret", "x-api-key": "" },
  ])("conflicting headers return HTTP 400 and a clear JSON-RPC error", async headers => {
    const { response, payload, text } = await rpc({ headers });
    expect(response.status).toBe(400);
    expect(response.headers.get("content-type")).toContain("application/json");
    expect(payload).toMatchObject({ jsonrpc: "2.0", id: 403, error: {
      code: -32600, message: expect.stringMatching(/Authorization.*x-api-key.*(match|conflict|disagree)/i),
    } });
    expect(text).not.toContain("bearer_secret");
    expect(text).not.toContain("alias_secret");
    expect(originFetch).not.toHaveBeenCalled();
  });

  it.each(["", "two words", "Bearer alias_secret"])("malformed x-api-key is refused without an origin call: %j", async key => {
    const { payload } = await rpc({ headers: { "x-api-key": key } });
    const { result, value } = readEnvelope(payload);
    expect(result.isError).toBe(true);
    expect(value).toMatchObject({ status: 401, body: { error: { code: "missing_api_key" } } });
    expect(originFetch).not.toHaveBeenCalled();
  });

  describe.each(["true", "false"])("DATA_SPLIT_ENABLED=%s", split => {
    it.each(dataCalls)("$name requires a key even with MCP_REQUIRE_API_KEY=false", async params => {
      for (const setting of [undefined, "true", "false"]) {
        const { response, payload } = await rpc({ params, env: {
          ...ENV, DATA_SPLIT_ENABLED: split, MCP_REQUIRE_API_KEY: setting, RANK: via,
        } });
        expect(response.status).toBe(200);
        const { result, value } = readEnvelope(payload);
        expect(result.isError).toBe(true);
        expect(value).toMatchObject({ status: 401, body: { error: { code: "missing_api_key" } } });
      }
      expect(via.fetch).not.toHaveBeenCalled();
      expect(originFetch).not.toHaveBeenCalled();
    });
  });

  describe("MODEL-675: a test_ sandbox key", () => {
    const sandboxKey = { authorization: "Bearer test_mcp_sandbox" };
    const snapshot = "snap_0000000000000000";
    it.each([
      {
        params: { name: "decide", arguments: { spec_version: 1, optimize: { min: "offering.cost_per_task" } } },
        path: "/v1/decide", method: "POST",
        body: { contract_version: "3.0", snapshot, signature_verified: false, status: "partial",
          answer: { leader: "sandbox/fixture-small" }, results: [], warnings: [] },
      },
      {
        params: { name: "policy_check", arguments: { policy: { licence: { prohibited: ["cc-by-nc-4.0"] } } } },
        path: "/v1/policy-check", method: "POST",
        body: { schema_version: "2.0", sandbox: true, result: [{ model_id: "sandbox/fixture-open" }] },
      },
      {
        params: { name: "vocab", arguments: { section: "models" } },
        path: "/v1/vocabulary", method: "GET",
        body: { snapshot, models: { "sandbox/fixture-open": { name: "Sandbox Open" } } },
      },
    ])("$params.name reaches the Worker sandbox through RANK and is answered", async ({ params, path, method, body }) => {
      via.fetch.mockImplementation(async () => Response.json(body, { headers: { "x-modelspec-tier": "sandbox" } }));
      const { payload } = await rpc({ params, headers: sandboxKey, env: { ...ENV, DATA_SPLIT_ENABLED: "true", RANK: via } });
      const { result, value } = readEnvelope(payload);
      expect(result.isError).toBe(false);
      expect(value.status).toBe(200);
      expect(JSON.stringify(value.body)).toContain("sandbox/fixture-");
      expect(via.fetch).toHaveBeenCalledOnce();
      const [input, init] = via.fetch.mock.calls[0] ?? [];
      const request = input instanceof Request ? input : new Request(String(input), init);
      expect(new URL(request.url).pathname).toBe(path);
      expect(request.method).toBe(method);
      expect(request.headers.get("authorization")).toBe("Bearer test_mcp_sandbox");
      expect(originFetch).not.toHaveBeenCalled();
    });
  });

  describe.each([
    { name: "list_use_cases", arguments: {}, split: "true" },
    { name: "list_use_cases", arguments: {}, split: "false" },
    { name: "model_info", arguments: { model_id: "lab/model" }, split: "false" },
    { name: "vocab", arguments: { section: "models" }, split: "false" },
  ])("static data authorization for $name with split=$split", ({ name, arguments: args, split }) => {
    const headers = { authorization: "Bearer issued_live_key" };
    const params = { name, arguments: args };
    const env = { ...ENV, DATA_SPLIT_ENABLED: split, RANK: via };

    it.each([
      { status: 401, code: "invalid_api_key" },
      { status: 403, code: "key_revoked" },
      { status: 400, code: "sandbox_not_available" },
      { status: 503, code: "access_store_not_configured" },
      { status: 500, code: "tier_not_configured" },
    ])("preserves the API's $code refusal before reading data", async ({ status, code }) => {
      const body = { error: { code }, result: [] };
      via.fetch.mockImplementation(async () => Response.json(body, { status }));
      const { payload } = await rpc({ params, headers, env });
      const { result, value } = readEnvelope(payload);
      expect(value).toEqual({ status, body });
      expect(result.isError).toBe(true);
      expect(via.fetch).toHaveBeenCalledOnce();
      expect(originFetch).not.toHaveBeenCalled();
    });

    it.each([
      { status: 200, body: {} },
      { status: 200, body: { authenticated: false } },
      { status: 200, body: { authenticated: "true" } },
      { status: 200, body: { authenticated: true, sandbox: true } },
      { status: 200, body: "not JSON" },
      { status: 201, body: { authenticated: true } },
      { status: 500, body: { authenticated: true } },
    ])("requires a successful authentication result ($status, $body)", async ({ status, body }) => {
      via.fetch.mockImplementation(async () => Response.json(body, { status }));
      const { payload } = await rpc({ params, headers, env });
      expect(readEnvelope(payload).result.isError).toBe(true);
      expect(originFetch).not.toHaveBeenCalled();
    });

    it("refuses an unavailable authentication origin without exposing credentials", async () => {
      via.fetch.mockRejectedValue(new Error("Authorization: Bearer issued_live_key"));
      const { payload, text } = await rpc({ params, headers, env });
      expect(readEnvelope(payload)).toMatchObject({
        result: { isError: true }, value: { status: 0, body: { error: { code: "origin_unreachable" } } },
      });
      expect(text).not.toContain("issued_live_key");
      expect(originFetch).not.toHaveBeenCalled();
    });

    it("checks authorization for each read and keeps credentials off the static origin", async () => {
      via.fetch.mockImplementation(async () => Response.json({ authenticated: true }));
      originFetch.mockImplementation(async () => {
        expect(via.fetch).toHaveBeenCalledOnce();
        return Response.json({ models: {}, profiles: {} });
      });
      const admitted = await rpc({ params, headers, env });
      expect(readEnvelope(admitted.payload).result.isError).toBe(false);
      expect(via.fetch).toHaveBeenCalledWith("https://api.modelspec.dev/v1/auth-check", expect.any(Object));
      const authHeaders = new Headers(via.fetch.mock.calls[0]?.[1]?.headers);
      expect(authHeaders.get("authorization")).toBe("Bearer issued_live_key");
      expect(authHeaders.get("cache-control")).toBe("no-store");
      const staticHeaders = new Headers(originFetch.mock.calls[0]?.[1]?.headers);
      expect(staticHeaders.has("authorization")).toBe(false);
      expect(staticHeaders.has("x-api-key")).toBe(false);

      via.fetch.mockImplementation(async () => Response.json({ error: { code: "key_revoked" } }, { status: 403 }));
      const refused = await rpc({ params, headers, env });
      expect(readEnvelope(refused.payload).value.status).toBe(403);
      expect(via.fetch).toHaveBeenCalledTimes(2);
      expect(originFetch).toHaveBeenCalledOnce();
    });
  });

  it("never includes header keys in auth errors or logs", async () => {
    const logs = ["log", "info", "debug", "warn", "error", "trace"] as const;
    const spies = logs.map(method => vi.spyOn(console, method).mockImplementation(() => {}));
    for (const headers of [
      { authorization: "Bearer private_bearer_value", "x-api-key": "private_alias_value" },
      { "x-api-key": "private_alias_value invalid" },
      { "x-api-key": "private_alias_value" },
    ]) {
      originFetch.mockImplementation(async () => Response.json({ error: { code: "invalid_api_key" } }, { status: 401 }));
      const { text } = await rpc({ headers });
      expect(text).not.toContain("private_bearer_value");
      expect(text).not.toContain("private_alias_value");
    }
    const logged = JSON.stringify(spies.map(spy => spy.mock.calls));
    expect(logged).not.toContain("private_bearer_value");
    expect(logged).not.toContain("private_alias_value");
  });

  it("does not expose credentials from an origin transport exception", async () => {
    via.fetch.mockRejectedValue(new Error("Request failed with Authorization: Bearer transport_secret"));
    const errorLog = vi.spyOn(console, "error").mockImplementation(() => {});
    const { payload, text } = await rpc({
      headers: { authorization: "Bearer transport_secret" }, env: { ...ENV, RANK: via },
    });
    expect(readEnvelope(payload).value).toMatchObject({
      status: 0, body: { error: { code: "origin_unreachable" } },
    });
    expect(text).not.toContain("transport_secret");
    expect(JSON.stringify(errorLog.mock.calls)).not.toContain("transport_secret");
  });

  it("serves a public cacheable server card matching tools/list and initialize", async () => {
    const env = { ...ENV, MCP_REQUIRE_API_KEY: "true", RANK: via };
    const response = await workerFetch(new Request("http://localhost/.well-known/mcp/server-card.json"), env, context);
    expect(response.status).toBe(200);
    expect(response.headers.get("content-type")).toContain("application/json");
    expect(response.headers.get("cache-control")).toBe("public, max-age=300");
    expect(response.headers.get("access-control-allow-origin")).toBe("*");
    expect(response.headers.get("access-control-allow-methods")).toBe("GET");
    expect(response.headers.get("access-control-allow-headers")).toBe("Content-Type");
    const card = z.object({
      $schema: z.literal("https://static.modelcontextprotocol.io/schemas/mcp-server-card/v1.json"),
      version: z.literal("1.0"),
      protocolVersion: z.string(),
      transport: z.object({ type: z.literal("streamable-http"), endpoint: z.literal("/mcp") }),
      capabilities: z.object({ tools: z.object({}) }),
      serverInfo,
      authentication: z.object({ required: z.literal(true), schemes: z.array(z.string()) }),
      tools: z.array(tool),
    }).parse(await response.json());
    const listed = z.object({ result: z.object({ tools: z.array(tool) }) }).parse(
      (await rpc({ method: "tools/list", params: {}, env })).payload,
    );
    const initialized = z.object({ result: z.object({ serverInfo }) }).parse(
      (await rpc({ method: "initialize", params: initializeParams, env })).payload,
    );
    expect(card.tools).toEqual(listed.result.tools);
    expect(card.tools).toHaveLength(9);
    expect(card.authentication.schemes).toContain("bearer");
    expect(card.serverInfo).toEqual(initialized.result.serverInfo);
    expect(card.serverInfo).toEqual({ name: "modelspec", version: "model-403-test-commit" });
    expect(originFetch).not.toHaveBeenCalled();
    expect(via.fetch).not.toHaveBeenCalled();
  });
});
