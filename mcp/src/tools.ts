import {
  DEFAULT_NEGOTIATED_PROTOCOL_VERSION,
  type McpServer,
} from "@modelcontextprotocol/server";
import type { z } from "zod";

import agentCopy from "./agent-copy.json";
import { jsonBody, type McpFactoryContext, type OriginClients } from "./auth";
import { decideReportContent, fitDecideEnvelope } from "./budget";
import {
  asToolResult,
  fetchOrigin,
  incomingClientAddress,
  modelCardUrl,
} from "./origin";
import { defaultDecideRequest, isRecord } from "./schema";
import { lookupVocabulary, vocabInput, vocabularyResponse } from "./vocabulary";

type VocabArgs = z.infer<typeof vocabInput>;

export async function handleModelInfo(
  env: Env,
  clients: OriginClients,
  model_id: string,
) {
  const located = modelCardUrl(env.EXPORT_ORIGIN, model_id);
  if ("error" in located) {
    return {
      content: [{ type: "text" as const, text: located.error }],
      isError: true,
    };
  }
  if (env.DATA_SPLIT_ENABLED === "true") {
    const envelope = await clients.fetchDisplayVocabulary(`?model_id=${encodeURIComponent(model_id)}`);
    if (envelope.status < 400 && isRecord(envelope.body) && isRecord(envelope.body.models)) {
      envelope.body = envelope.body.models[model_id] ?? null;
    }
    return asToolResult(envelope);
  }
  return asToolResult(await clients.fetchStaticData(located.origin));
}

export async function handleDecide(
  env: Env,
  clients: OriginClients,
  mcpServer: McpServer,
  mcpCtx: McpFactoryContext,
  spec: unknown,
) {
  const origin = `${env.RANK_API_ORIGIN.replace(/\/$/, "")}/v1/decide`;
  const envelope = fitDecideEnvelope(await clients.fetchDecision(origin, defaultDecideRequest(spec)));
  const result = asToolResult(envelope);
  if (result.isError) return result;
  const protocolVersion = mcpServer.server.getNegotiatedProtocolVersion()
    ?? mcpCtx.requestInfo?.headers.get("mcp-protocol-version")
    ?? DEFAULT_NEGOTIATED_PROTOCOL_VERSION;
  return {
    ...result,
    content: [
      ...result.content,
      decideReportContent(envelope.body, protocolVersion),
    ],
  };
}

export async function handleVocab(
  env: Env,
  clients: OriginClients,
  args: VocabArgs,
) {
  const section = args.section ?? "starter";
  const split = env.DATA_SPLIT_ENABLED === "true";
  const query = new URLSearchParams({ section, detail: args.detail ?? "compact" });
  if (args.search !== undefined) query.set("search", args.search);
  if (args.id !== undefined) query.append("id", args.id);
  for (const id of args.ids ?? []) query.append("ids", id);
  if (args.offset !== undefined) query.set("offset", String(args.offset));
  if (args.limit !== undefined) query.set("limit", String(args.limit));
  const origin = `${env.EXPORT_ORIGIN.replace(/\/$/, "")}/api/decision/vocabulary.json`;
  const envelope = split ? await clients.fetchDisplayVocabulary(`?${query}`) : await clients.fetchStaticData(origin);
  if (envelope.status > 0 && envelope.status < 400 && isRecord(envelope.body)) {
    // Older Workers ignore lookup parameters and return the full vocabulary.
    // Keep agent responses compact while the two Workers roll out independently.
    const selected = split && !("vocabulary_version" in envelope.body)
      ? envelope.body
      : lookupVocabulary(envelope.body, args);
    // Only a search or id lookup carries the cross-section keys; a plain lookup keeps its old body.
    envelope.body = "matches" in selected
      ? vocabularyResponse(selected[section], args, { facets: [], domains: [], templates: [], models: {}, estate: {}, ...selected })
      : vocabularyResponse(selected[section], args);
  }
  const result = asToolResult(envelope);
  // A failed lookup gets no "call decide next" hint: the agent should fix the lookup first.
  if (result.isError) return result;
  return {
    ...result,
    content: [...result.content, { type: "text" as const, text:
      isRecord(envelope.body) && typeof envelope.body.next === "string" ? envelope.body.next
        : section === "starter" ? agentCopy.vocab.next.starter : agentCopy.vocab.next.lookup }],
  };
}

export async function handleFeedback(
  env: Env,
  mcpCtx: McpFactoryContext,
  args: Record<string, unknown>,
) {
  const origin = `${env.RANK_API_ORIGIN.replace(/\/$/, "")}/v1/feedback`;
  const headers = new Headers({ "content-type": "application/json" });
  // The rank Worker limits feedback per caller. Through the service binding
  // it sees no caller address of its own, so this one is forwarded. It is
  // an HMAC input there and is never stored.
  const address = incomingClientAddress(mcpCtx.requestInfo);
  if (address) headers.set("x-modelspec-client-ip", address);
  return asToolResult(
    await fetchOrigin(
      origin,
      { method: "POST", headers, body: jsonBody({ ...args, client: "mcp" }) },
      env.RANK,
    ),
  );
}
