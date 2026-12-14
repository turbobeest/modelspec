import {
  DEFAULT_NEGOTIATED_PROTOCOL_VERSION,
  SUPPORTED_PROTOCOL_VERSIONS,
  type TextContent,
} from "@modelcontextprotocol/server";

import { CURRENT_CONTRACT_VERSION } from "./contract-version";
import { asToolResult, type OriginEnvelope } from "./origin";
import { isRecord } from "./schema";

/** Compact UTF-8 budget for the MCP text: origin envelope plus decisionSummary. */
export const AGENT_BYTES = 16_384;

/** Bounded representation both overflow notices stamp. */
export const CURRENT_BOUNDED_VERSION = "2.0";

type DecisionBody = {
  status?: unknown;
  answer?: unknown;
  results?: unknown;
  may_qualify?: unknown;
  model_evidence?: unknown;
};

function answerSummary(answer: unknown): string {
  if (!isRecord(answer) || !Array.isArray(answer.members)) return "answer: none";
  const members = answer.members.filter((m): m is string => typeof m === "string");
  // Bounded like the top-models list; the body's answer.members stays complete.
  const shown = members.slice(0, 5).join(", ");
  const more = members.length > 5 ? ` and ${members.length - 5} more in answer.members` : "";
  if (answer.kind === "tied") return `answer: tied among ${shown}${more}`;
  return `answer: ${shown || "none"}`;
}

export function decisionSummary(body: unknown): string {
  const decision: DecisionBody = isRecord(body) ? body : {};
  const status = typeof decision.status === "string" ? decision.status : "unknown";
  // A drill-down carries no result or may_qualify rows by design: summarise the
  // answer and the one model it explains, never "top models: none".
  if (isRecord(decision.model_evidence)) {
    const detail = decision.model_evidence;
    const model = typeof detail.model === "string" ? detail.model : "unknown";
    const modelStatus = typeof detail.status === "string" ? detail.status : "unknown";
    const rank = typeof detail.rank === "number" ? `rank ${detail.rank}` : "unranked";
    return (
      `status: ${status}; ${answerSummary(decision.answer)}; ` +
      `evidence for: ${model} (${modelStatus}, ${rank})`
    );
  }
  const results = Array.isArray(decision.results) ? decision.results : [];
  const models = results
    .flatMap((result) => {
      if (!isRecord(result) || !isRecord(result.offering)) return [];
      const model = result.offering.model;
      return typeof model === "string" ? [model] : [];
    })
    .filter((model, index, all) => all.indexOf(model) === index)
    .slice(0, 5);
  const mayQualify = Array.isArray(decision.may_qualify)
    ? decision.may_qualify.length
    : 0;
  return (
    `status: ${status}; top models: ${models.length ? models.join(", ") : "none"}; ` +
    `may qualify: ${mayQualify}`
  );
}

function utf8Bytes(text: string): number {
  return new TextEncoder().encode(text).length;
}

export function compareModelsResult(envelope: OriginEnvelope) {
  if (utf8Bytes(JSON.stringify(envelope)) <= AGENT_BYTES) return asToolResult(envelope);
  const content: TextContent = {
    type: "text", text: JSON.stringify({
      error: {
        code: "response_too_large",
        message: "The compare-models response exceeded the MCP 16 KB budget. No comparison data was returned.",
      },
    }),
  };
  return { content: [content], isError: true };
}

export function decideReportContent(
  body: unknown,
  protocolVersion = DEFAULT_NEGOTIATED_PROTOCOL_VERSION,
): TextContent {
  if (
    SUPPORTED_PROTOCOL_VERSIONS.includes(protocolVersion) &&
    protocolVersion >= "2024-11-05" &&
    isRecord(body) && typeof body.summary_for_user === "string"
  ) {
    return { type: "text", text: body.summary_for_user, annotations: { audience: ["user"] } };
  }
  return { type: "text", text: decisionSummary(body) };
}

function envelopeBytes(envelope: OriginEnvelope): number {
  const packed = utf8Bytes(JSON.stringify(envelope));
  const summarised = envelope.status !== 0 && envelope.status < 400;
  // Fit either protocol's second text, including the duplicate user paragraph.
  const reportBytes = Math.max(
    utf8Bytes(decisionSummary(envelope.body)),
    utf8Bytes(decideReportContent(envelope.body).text),
  );
  return packed + (summarised ? reportBytes : 0);
}

function offeringModel(row: Record<string, unknown>): string | undefined {
  if (isRecord(row.offering) && typeof row.offering.model === "string") return row.offering.model;
  return typeof row.model === "string" ? row.model : undefined;
}

function slimOffering(row: Record<string, unknown>): Record<string, unknown> | undefined {
  if (!isRecord(row.offering) || typeof row.offering.model !== "string") return undefined;
  const offering: Record<string, unknown> = { model: row.offering.model };
  for (const key of ["provider", "region", "tier"]) {
    const value = row.offering[key];
    if (typeof value === "string") offering[key] = value;
  }
  return offering;
}

function fetchPointer(model: string | undefined): string {
  const drill = model ? `evidence_for: ${model}` : "evidence_for: <model>";
  return (
    "explanation.omitted counts records removed from this bounded answer. " +
    `Resend this spec with ${drill} for one model's evidence; ` +
    "narrow fields or lower limit; " +
    "or POST /v1/decide without fields for the complete Decision."
  );
}

function listCount(value: unknown): number {
  return Array.isArray(value) ? value.length : 0;
}

function addCount(omitted: Record<string, unknown>, key: string, count: number) {
  if (count <= 0) return;
  const prior = omitted[key];
  omitted[key] = (typeof prior === "number" && Number.isFinite(prior) ? prior : 0) + count;
}

/**
 * Last-resort notice when a caller asked for a body the Worker did not bound
 * (for example fields: null). Keeps the answer, status, warnings, coverage,
 * summary_for_user, must_mention, next_move and one slim top result. Does not call the
 * Worker again.
 */
function slimDecision(body: Record<string, unknown>): Record<string, unknown> {
  const results = Array.isArray(body.results) ? body.results.filter(isRecord) : [];
  const first = results[0];
  const members =
    isRecord(body.answer) && Array.isArray(body.answer.members)
      ? body.answer.members.filter((model): model is string => typeof model === "string")
      : [];
  const detail = isRecord(body.model_evidence) ? body.model_evidence : undefined;
  const model =
    (detail && typeof detail.model === "string" ? detail.model : undefined) ??
    (first ? offeringModel(first) : undefined) ??
    members[0];
  const omitted: Record<string, unknown> = {};
  if (isRecord(body.explanation) && isRecord(body.explanation.omitted)) {
    for (const [key, value] of Object.entries(body.explanation.omitted)) {
      if (typeof value === "number" && Number.isFinite(value)) addCount(omitted, key, value);
    }
  }
  addCount(omitted, "results", results.length - (first ? 1 : 0));
  addCount(omitted, "may_qualify", listCount(body.may_qualify));
  for (const key of ["by_model", "blend", "top", "near_misses", "number_origins", "sources", "constraint_costs", "tipping_points"]) {
    addCount(omitted, key, listCount(body[key]));
  }
  if (isRecord(body.bands)) {
    addCount(
      omitted,
      "bands",
      ["best", "rest", "thin"].reduce(
        (sum, key) => sum + listCount(isRecord(body.bands) ? body.bands[key] : undefined),
        0,
      ),
    );
  }
  if (isRecord(body.eliminated)) {
    for (const key of ["models", "model_groups", "funnel"]) {
      addCount(omitted, `eliminated.${key}`, listCount(body.eliminated[key]));
    }
  }
  if (first) {
    for (const key of ["evidence", "contributions", "estimates", "refinement_estimates", "plans"]) {
      addCount(omitted, `results.${key}`, listCount(first[key]));
    }
  }
  const notice: Record<string, unknown> = {};
  if (body.representation === "bounded" || typeof body.contract_version === "string" || typeof body.projects_contract === "string") {
    notice.representation = "bounded";
    notice.bounded_version = CURRENT_BOUNDED_VERSION;
    notice.projects_contract =
      typeof body.projects_contract === "string"
        ? body.projects_contract
        : typeof body.contract_version === "string"
          ? body.contract_version
          : CURRENT_CONTRACT_VERSION;
  }
  for (const key of [
    "decision_id", "snapshot", "signature_verified", "spec_hash", "explain", "status",
    "answer", "warnings", "truncated", "out_of_lineup", "relax", "relax_to", "relax_single", "feedback",
    "reading", "coverage", "summary_for_user", "must_mention", "next_move", "member_evidence",
    "with_estate", "relax_task_tokens", "excluded_plans",
  ]) {
    if (key in body) notice[key] = body[key];
  }
  if (first) {
    const row: Record<string, unknown> = {};
    if (typeof first.rank === "number") row.rank = first.rank;
    if (typeof first.model === "string") row.model = first.model;
    const offering = slimOffering(first);
    if (offering) row.offering = offering;
    row.warnings = Array.isArray(first.warnings) ? first.warnings : [];
    notice.results = [row];
  } else {
    notice.results = [];
  }
  notice.may_qualify = [];
  if (detail) {
    const evidenceGroups = listCount(detail.evidence);
    const contributions = listCount(detail.contributions);
    if (evidenceGroups) omitted["model_evidence.evidence"] = evidenceGroups;
    if (contributions) omitted["model_evidence.contributions"] = contributions;
    notice.model_evidence = {
      model: detail.model,
      status: detail.status,
      offering: isRecord(detail.offering) ? slimOffering({ offering: detail.offering }) ?? detail.offering : detail.offering,
      rank: typeof detail.rank === "number" ? detail.rank : null,
      evidence: [],
      contributions: [],
      unknown: [],
      reasons: [],
      warnings: Array.isArray(detail.warnings) ? detail.warnings : [],
    };
  }
  if (Object.keys(omitted).length === 0) omitted.trimmed = 1;
  const priorNotApplied =
    isRecord(body.explanation) && Array.isArray(body.explanation.not_applied)
      ? body.explanation.not_applied
      : [];
  notice.explanation = {
    not_applied: priorNotApplied,
    omitted,
    note: "Projected rows are incomplete; omissions are not eliminations or absent evidence.",
    fetch: fetchPointer(model),
  };
  return notice;
}

function slimError(body: unknown): Record<string, unknown> {
  const error = isRecord(body) && isRecord(body.error) ? body.error : undefined;
  const code = error && typeof error.code === "string" ? error.code : "trimmed";
  const message = error && typeof error.message === "string"
    ? error.message
    : "The response exceeded 16 KB.";
  return {
    error: {
      code,
      message,
      fetch: "Retry with a narrower spec, or POST /v1/decide without fields for the complete Decision.",
    },
  };
}

function withinBudget(envelope: OriginEnvelope): boolean {
  return envelopeBytes(envelope) <= AGENT_BYTES;
}

function trimmedError(): Record<string, unknown> {
  return {
    error: {
      code: "trimmed",
      message: "The response exceeded 16 KB. Retry with a narrower spec.",
      fetch: "Retry with a narrower spec, or POST /v1/decide without fields for the complete Decision.",
    },
  };
}

function noticeOmitted(body: Record<string, unknown>): Record<string, unknown> {
  if (isRecord(body.explanation) && isRecord(body.explanation.omitted)) return body.explanation.omitted;
  return {};
}

function shortText(value: unknown, fallback: string, max = 80): string {
  return typeof value === "string" && value.length > 0 && value.length <= max ? value : fallback;
}

/**
 * Replace an over-budget decide body. Under-budget bodies pass through.
 * The returned text stays within AGENT_BYTES and keeps status, answer,
 * summary_for_user, must_mention, next_move and fetch.
 */
export function fitDecideEnvelope(envelope: OriginEnvelope): OriginEnvelope {
  if (withinBudget(envelope)) return envelope;
  if (!isRecord(envelope.body) || "error" in envelope.body) {
    const next = { ...envelope, body: slimError(envelope.body) };
    if (withinBudget(next)) return next;
    return { ...envelope, body: trimmedError() };
  }
  const bare = slimDecision(envelope.body);
  const citationWarnings = Array.isArray(bare.warnings)
    && bare.warnings.includes("cite_only_not_machine_verified")
      ? ["cite_only_not_machine_verified"] : [];
  const fitted = { ...envelope, body: bare };
  if (withinBudget(fitted)) return fitted;
  const omitted = noticeOmitted(bare);
  if (Array.isArray(bare.excluded_plans)) {
    const plans = [...bare.excluded_plans];
    bare.excluded_plans = plans;
    while (plans.length > 0 && !withinBudget(fitted)) {
      plans.pop();
      addCount(omitted, "excluded_plans", 1);
    }
  }
  for (const key of ["reading", "feedback", "relax", "relax_to", "relax_task_tokens", "relax_single", "with_estate"]) {
    if (withinBudget({ ...envelope, body: bare })) break;
    if (!(key in bare)) continue;
    addCount(omitted, key, 1);
    delete bare[key];
  }
  if (!withinBudget({ ...envelope, body: bare }) && Array.isArray(bare.warnings) && bare.warnings.length > 0) {
    addCount(omitted, "warnings", bare.warnings.length - citationWarnings.length);
    bare.warnings = citationWarnings;
  }
  if (!withinBudget({ ...envelope, body: bare }) && "coverage" in bare) {
    addCount(omitted, "coverage", 1);
    delete bare.coverage;
  }
  if (!withinBudget({ ...envelope, body: bare }) && "model_evidence" in bare) {
    addCount(omitted, "model_evidence", 1);
    delete bare.model_evidence;
  }
  // Drop member evidence before shortening the answer. A popped member must
  // not leave its records behind, and the evidence list is what usually
  // makes this notice too large.
  if (!withinBudget({ ...envelope, body: bare }) && "member_evidence" in bare) {
    const evidence = bare.member_evidence;
    const count = Array.isArray(evidence) ? evidence.length : 1;
    addCount(omitted, "member_evidence", count);
    delete bare.member_evidence;
  }
  if (isRecord(bare.answer) && Array.isArray(bare.answer.members)) {
    const members = bare.answer.members.filter((model): model is string => typeof model === "string");
    bare.answer = { ...bare.answer, members };
    while (members.length > 0 && !withinBudget({ ...envelope, body: bare })) {
      members.pop();
      addCount(omitted, "answer.members", 1);
    }
  }
  if (withinBudget({ ...envelope, body: bare })) return { ...envelope, body: bare };
  const priorTrimmed = omitted.trimmed;
  const minimal: Record<string, unknown> = {
    representation: "bounded",
    bounded_version: CURRENT_BOUNDED_VERSION,
    projects_contract: shortText(bare.projects_contract, shortText(bare.contract_version, CURRENT_CONTRACT_VERSION), 16),
    status: shortText(bare.status, "trimmed"),
    answer: { kind: "tied", members: [] },
    warnings: citationWarnings,
    results: [],
    may_qualify: [],
    explanation: {
      not_applied: [],
      omitted: { ...omitted, trimmed: (typeof priorTrimmed === "number" ? priorTrimmed : 0) + 1 },
      note: "Projected rows are incomplete; omissions are not eliminations or absent evidence.",
      fetch: fetchPointer(undefined),
    },
  };
  if (typeof bare.summary_for_user === "string") {
    minimal.summary_for_user = bare.summary_for_user;
  }
  if (Array.isArray(bare.must_mention)) {
    minimal.must_mention = bare.must_mention.filter((item): item is string => typeof item === "string");
  }
  if ("next_move" in bare) minimal.next_move = bare.next_move;
  const last = { ...envelope, body: minimal };
  return withinBudget(last) ? last : { ...envelope, body: trimmedError() };
}
