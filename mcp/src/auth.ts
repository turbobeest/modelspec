import { z } from "zod";

import {
  fetchOrigin,
  incomingAuthorization,
  incomingClientAddress,
} from "./origin";

export type McpFactoryContext = {
  requestInfo?: Request;
};

export function jsonBody(value: unknown): string {
  return JSON.stringify(value);
}

function postInit(
  body: unknown,
  authorization: string | undefined,
): RequestInit {
  const headers = new Headers({ "content-type": "application/json" });
  if (authorization) headers.set("authorization", authorization);
  return { method: "POST", headers, body: jsonBody(body) };
}

export function createOriginClients(env: Env, mcpCtx: McpFactoryContext) {
  const authorization = incomingAuthorization(mcpCtx.requestInfo);

  function missingKey(origin: string) {
    if (/^Bearer +\S+$/i.test(authorization ?? "")) return null;
    return {
      origin,
      status: 401,
      body: {
        error: {
          code: "missing_api_key",
          message: "MCP data tools require an API key. Send Authorization: Bearer <key>. " +
            "Get one at https://modelspec.dev/pricing/.",
          how_to_get_a_key: "https://modelspec.dev/pricing",
          docs: "https://modelspec.dev/docs/api",
        },
        result: [],
      },
    };
  }

  async function fetchDisplayVocabulary(query = "") {
    const origin = `${env.RANK_API_ORIGIN.replace(/\/$/, "")}/v1/vocabulary${query}`;
    const refusal = missingKey(origin);
    if (refusal) return refusal;
    const headers = new Headers();
    if (authorization) headers.set("authorization", authorization);
    const address = incomingClientAddress(mcpCtx.requestInfo);
    if (address) headers.set("CF-Connecting-IP", address);
    return fetchOrigin(origin, { headers }, env.RANK);
  }

  async function fetchDecision(origin: string, body: unknown) {
    const refusal = missingKey(origin);
    if (refusal) return refusal;
    return fetchOrigin(origin, postInit(body, authorization), env.RANK);
  }

  async function fetchStaticData(origin: string) {
    const refusal = missingKey(origin);
    if (refusal) return refusal;
    const authOrigin = `${env.RANK_API_ORIGIN.replace(/\/$/, "")}/v1/auth-check`;
    const headers = new Headers({ "cache-control": "no-store" });
    if (authorization) headers.set("authorization", authorization);
    const checked = await fetchOrigin(authOrigin, { headers }, env.RANK);
    if (checked.status === 0 || checked.status >= 400) return checked;
    if (checked.status !== 200 || !z.strictObject({ authenticated: z.literal(true) }).safeParse(checked.body).success) {
      return {
        origin: authOrigin,
        status: 502,
        body: { error: {
          code: "authentication_unavailable",
          message: "The origin did not confirm live data authorization. Retry later.",
        } },
      };
    }
    return fetchOrigin(origin);
  }

  return { fetchDisplayVocabulary, fetchDecision, fetchStaticData };
}

export type OriginClients = ReturnType<typeof createOriginClients>;
