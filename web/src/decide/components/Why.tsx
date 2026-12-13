import { useState } from "react";
import type { ReactNode } from "react";
import {
  TYPES,
  fmtB,
  fmtCI,
  money,
  per1M,
  num,
  daysAgo,
  utcDay,
  status,
  reason,
} from "../adapter";
import { facetName } from "../adapter/condition-label";
import {
  NOT_APPLICABLE_GLYPH,
  NOT_APPLICABLE_STATE,
  noCreditLine,
  noWeightLine,
  notApplicableLine,
} from "../adapter/not-applicable";
import { priceStaleLabel } from "../adapter/staleness";
import { useVocab } from "../vocabulary/context";
import type { AdapterDecision, Evidence, Row, Spec } from "../adapter";

/** The stale label beside a verified price; the day is read at render, never at module load. */
function priceNote(verifiedAt: string | undefined) {
  const label = priceStaleLabel(verifiedAt, new Date());
  return label ? <small className="stale-label"> {label}</small> : null;
}
export function Why({
  decision,
  spec,
  row,
  onRelax,
  details = "ready",
  recovery,
  onProvenance,
  boardRanked,
}: {
  decision: AdapterDecision;
  spec: Spec;
  row: Row | null;
  onRelax: (i: number) => void;
  /** Whether the `full` explanation behind a summary is still coming, or failed. */
  details?: "loading" | "ready" | "unavailable";
  recovery?: ReactNode;
  onProvenance: (e: Evidence) => void;
  boardRanked: boolean;
}) {
  const vocab = useVocab(),
    { label } = vocab;
  // Ages count to the current UTC day, read at render (MODEL-616).
  const today = utcDay(new Date());
  const [whyNot, setWhyNot] = useState(""),
    e = decision.explanation,
    compare = e.rows.find((r) => r.m.id === whyNot);
  const detailStatus = decision.explain === "full" ? null : details === "loading" ? (
    <p className="details-loading" role="status">
      Loading the detailed explanation: prices, context length and
      evidence sources appear here when it arrives.
    </p>
  ) : (
    <div className="limit-notice" role="alert">
      <p>
        Detailed explanation unavailable for this request: the decision service
        answered with its summary, so facts such as prices and context length
        are not shown.
      </p>
      {recovery}
    </div>
  );
  if (!row)
    return (
      <section className="panel why-panel" aria-label="Why this model">
        {detailStatus}
        <p>Select a model to inspect its evidence and conditions.</p>
      </section>
    );
  const m = row.m,
    o = row.best.o,
    ranked = boardRanked ? e.feasible.find((r) => r.m.id === m.id) : undefined,
    insep = e.insep(ranked),
    bd = decision.benchmarks[spec.bench],
    result = decision.results.find((item) => item.offering.model === `${m.lab}/${m.id}`);
  const tied = (candidate: Row) => decision.answer?.kind === "tied"
    && decision.answer.members.includes(`${candidate.m.lab}/${candidate.m.id}`);
  const estimatePart =
    spec.basis === "estimate" && spec.domain
      ? result?.contributions.find(
          (part) => part.dimension.replace(/^-/, "") === spec.domain,
        )
      : undefined;
  const topDrivers = (estimatePart?.evidence ?? [])
    .filter((item) => item.estimate_weight != null)
    .slice()
    .sort(
      (a, b) =>
        (b.estimate_weight ?? 0) - (a.estimate_weight ?? 0) ||
        a.benchmark.localeCompare(b.benchmark),
    )
    .slice(0, 3);
  const notSeparable = result?.warnings.includes("not_separable") || insep.length > 0;
  const dims = [
    {
      key: "cap",
      fact: spec.basis === "estimate" && spec.domain ? spec.domain : spec.bench,
      name: vocab.basisName(spec),
      value:
        fmtB(spec.bench, row.cap) +
        (row.capR ? " " + fmtCI(spec.bench, row.capR) : ""),
      range: e.feasible.flatMap((r) => (r.cap === null ? [] : [r.cap])),
      fmt: (v: number) => fmtB(spec.bench, v),
    },
    {
      key: "cost",
      fact: "offering.cost_per_task",
      name: "$ per task",
      value: money(row.cost),
      range: e.feasible.flatMap((r) => (r.cost === null ? [] : [r.cost])),
      fmt: money,
    },
    {
      key: "speed",
      fact: "offering.speed.throughput",
      name: "Output throughput",
      value: row.tps === null ? "unknown" : row.tps + " tok/s",
      range: e.feasible.flatMap((r) => (r.tps === null ? [] : [r.tps])),
      fmt: (v: number) => v + " tok/s",
    },
  ] as const;
  return (
    <section className="panel why-panel" aria-label="Why this model">
      {detailStatus}
      <div className="why-heading">
        <div>
          <div className="eyebrow">Why this model</div>
          <h2>{m.name}</h2>
          <p>
            {m.labName} ·{" "}
            {m.rel
              ? `released ${m.rel} (${daysAgo(m.rel, today)} days ago)`
              : "release date not available in this response"}
          </p>
          <div className="inline">
            <span className="badge">
              {m.type ? (vocab.types[m.type] ?? TYPES[m.type]) : "Class not available in this response"}
            </span>
            <span className="badge">
              {m.open === null
                ? "Weights not available in this response"
                : m.open
                  ? "Open weights"
                  : "Closed weights"}
              {m.lic ? ` · ${m.lic}` : ""}
            </span>
            {m.provisional && <span className="badge warn">Provisional</span>}
            {m.status === "retired" && (
              <span className="badge bad">Retired</span>
            )}
          </div>
        </div>
        <div className="why-status">
          <strong
            className={
              status(row) === "May qualify"
                ? "warn"
                : row.status === 1
                  ? "good"
                  : ""
            }
          >
            {status(row)}
            {ranked && !tied(row) ? ` · #${row.rank} of ${e.feasible.length}` : ""}
          </strong>
          <small>
            {reason(row) ||
              `Best offering: ${o.provider}, ${money(row.cost)} per task`}
          </small>
          {result && (result.p_best !== null || result.top3_stability !== null) && (
            <small>
              {result.p_best !== null && `Chance of being best: ${Math.round(result.p_best * 100)}%`}
              {result.p_best !== null && result.top3_stability !== null && " · "}
              {result.top3_stability !== null &&
                `Top-3 stability ${Math.round(result.top3_stability * 100)}%`}
            </small>
          )}
        </div>
      </div>
      {m.provisional && (
        <div className="provisional">
          {m.rel ? `Released ${daysAgo(m.rel, today)} days ago.` : "Release date not available."}{" "}
          {m.bench.filter((b) => b.by === "lab").length} lab-reported scores,{" "}
          {m.bench.filter((b) => b.by === "indep").length} independent. Speed
          not yet measured. Scheduled updates at +1, +7 and +30 days.
        </div>
      )}
      {m.status === "retired" && (
        <div className="retired">
          Retired {m.retiredOn}. Kept in the live archive so past decisions stay
          reproducible; excluded while “Offered now” is on.
        </div>
      )}
      {result?.warnings.includes("proxy_evidence_only") && (
        <div className="note">
          <strong>Proxy evidence only.</strong>{" "}
          No direct benchmark currently measures this model in the requested domain;
          the estimate is deliberately less certain.
        </div>
      )}
      {notSeparable && (
        <div className="note">
          <strong>Not separable: intervals overlap.</strong>{" "}
          {insep.length > 0 && (
            <>
              {insep
                .map(
                  (r) =>
                    `${r.m.name}: ${fmtB(spec.bench, r.cap)} ${r.capR ? fmtCI(spec.bench, r.capR) : "no interval"}`,
                )
                .join("; ")}{" "}
              vs {m.name}: {fmtB(spec.bench, row.cap)}{" "}
              {row.capR && fmtCI(spec.bench, row.capR)}. The order between them is
              decided by cost and speed.
            </>
          )}
        </div>
      )}
      <div className="why-columns">
        <div>
          <div className="eyebrow">Why it ranks here</div>
          {ranked ? (
            dims
              .filter((d) => vocab.weightKeys.includes(d.key))
              .map((d) => (
              <div className="contribution" key={d.key}>
                <div>
                  <strong>{d.name}</strong>
                  <span>{d.value}</span>
                </div>
                <div
                  className="contribution-track"
                  aria-label={`${d.name} weight ${spec.w[d.key]}, earns ${Math.round(ranked.norm[d.key] * 100)} percent of it`}
                >
                  <span
                    className="weight-outline"
                    style={{ width: spec.w[d.key] * 100 + "%" }}
                  />
                  <span
                    className="earned"
                    style={{ width: ranked.parts[d.key] * 100 + "%" }}
                  />
                </div>
                <small>
                  {d.key === "cap"
                    ? (row.labOnly ? "Lab-reported" : "Independent") + " · "
                    : ""}
                  {d.range.length
                    ? "qualifying field " +
                      d.fmt(Math.min(...d.range)) +
                      " to " +
                      d.fmt(Math.max(...d.range))
                    : (row.notApplicableFacets ?? []).some((n) => n.facet === d.fact)
                      ? noWeightLine()
                      : "unknown, so it earns nothing here"}
                  {d.key === "cost"
                    ? vocab.vocabulary
                      ? ", compared linearly between the cheapest and the dearest"
                      : ", compared on a log scale"
                    : ""}
                </small>
                {d.key === "cost" && o.costFormula && (
                  <small className="formula">{o.costFormula}</small>
                )}
              </div>
            ))
          ) : (
            <p>
              Not ranked.{" "}
              {status(row) === "May qualify"
                ? "Models that may qualify are not ranked until the unknowns are resolved."
                : "Excluded models are not ranked."}
            </p>
          )}
          {(row.noCreditFacets ?? []).map((facet) => (
            <p className="contribution not-applicable" key={"credit-" + facet}>
              {noCreditLine(facetName(facet))}
            </p>
          ))}
          {(row.notApplicableFacets ?? []).map((item) => (
            <p className="muted" key={"na-" + item.facet}>
              {notApplicableLine(facetName(item.facet), item.reason)}
            </p>
          ))}
          <p className="muted">
            The outline is the weight you set; the fill is the share it earns.
            Conditions filter. They never add points.
          </p>
        </div>
        <div>
          <div className="eyebrow">Evidence, with provenance</div>
          {spec.basis === "estimate" && (
            <div className="estimate-drivers">
              <strong>Top drivers</strong>
              {topDrivers.length ? (
                <ul>
                  {topDrivers.map((driver) => (
                    <li key={driver.record_id ?? `${driver.benchmark}:${driver.date}`}>
                      <span>
                        {vocab.benchName(driver.benchmark)} ·{" "}
                        {Math.round((driver.estimate_weight ?? 0) * 100)}% influence ·{" "}
                        {driver.directness} · {driver.date}
                      </span>{" "}
                      {driver.citation && <small>Cited, not machine-verified</small>}
                      <a href={driver.source} target="_blank" rel="noreferrer">
                        Source ↗
                      </a>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="muted">Driver details are not available in this response.</p>
              )}
            </div>
          )}
          {m.bench
            .slice()
            .sort(
              (a, b) => a.b.localeCompare(b.b) || (a.by === "indep" ? -1 : 1),
            )
            .map((b, i) => (
              <div className="evidence-row" key={i}>
                <div>
                  <strong>{vocab.benchName(b.b)}</strong>
                  <span>
                    {fmtB(b.b, b.v)}{" "}
                    {b.ci === null ? "no interval" : fmtCI(b.b, b)}
                  </span>
                </div>
                <small>
                  {decision.benchmarks[b.b]?.unit ?? "unit not recorded"} · effort{" "}
                  {b.effort} · {b.harness} · {b.date}
                </small>
                {b.cited && <small>Cited, not machine-verified</small>}
                <button
                  className={"provenance " + (b.by === "lab" ? "note" : "")}
                  aria-label={`Provenance for ${vocab.benchName(b.b)} ${fmtB(b.b, b.v)}`}
                  onClick={() => onProvenance(b)}
                >
                  {b.by === "lab" ? "Lab-reported" : "Independent"} ↗
                </button>
              </div>
            ))}
          <dl className="facts">
            <div>
              <dt>Context</dt>
              <dd>
                {m.ctx === null
                  ? "not available in this response"
                  : num(m.ctx) + " tokens"}
              </dd>
            </div>
            <div>
              <dt>Licence</dt>
              <dd>
                {m.lic ?? "not available in this response"}
                {m.commercial === false ? " (no commercial use)" : ""}
              </dd>
            </div>
            <div>
              <dt>Origin jurisdiction</dt>
              <dd>{m.origin ?? "not available in this response"}</dd>
            </div>
            <div>
              <dt>Lifecycle</dt>
              <dd>{m.status ?? "not available in this response"}</dd>
            </div>
            <div>
              <dt>Offerings</dt>
              <dd>{m.offerings.length} providers</dd>
            </div>
          </dl>
          <div className="eyebrow">What the lab didn't report</div>
          <p>
            {Object.keys(decision.benchmarks)
              .filter(
                (b) =>
                  (m.type === null || decision.benchmarks[b].types.includes(m.type)) &&
                  !m.bench.some((x) => x.b === b && x.by === "lab"),
              )
              .map(vocab.benchName)
              .join(", ") ||
              `${m.labName} reported on every benchmark returned for this decision.`}
          </p>
        </div>
        <div>
          <div className="eyebrow">Condition checks · via {o.provider}</div>
          <ul className="checks">
            {spec.conds.map((c, i) => {
              const t = row.best.t[i],
                state =
                  t.na !== undefined
                    ? NOT_APPLICABLE_STATE
                    : t.s === 1
                    ? "pass"
                    : t.s === 0
                      ? "unknown"
                      : c.soft
                        ? "soft miss"
                        : "fail";
              return (
                <li key={i} aria-label={label(c) + ": " + state}>
                  <span
                    className={
                      t.na !== undefined
                        ? "muted"
                        : t.s === 1
                          ? "good"
                          : state === "fail"
                            ? "bad"
                            : "warn"
                    }
                  >
                    {t.na !== undefined
                      ? NOT_APPLICABLE_GLYPH
                      : t.s === 1
                        ? "✓"
                        : t.s === 0
                          ? "?"
                          : c.soft
                            ? "~"
                            : "✕"}
                  </span>
                  <div>
                    {label(c)}
                    {(t.why ?? t.na) && <small>{t.why ?? t.na}</small>}
                  </div>
                </li>
              );
            })}
          </ul>
          <div className="costs">
            <div className="eyebrow">What each condition costs you</div>
            {e.costs.map((c) => (
              <div key={c.i}>
                <div className="panel-heading">
                  <span>{c.label}</span>
                  <strong>
                    {c.pts === null
                      ? "unknown"
                      : c.pts === 0
                        ? "costs nothing"
                        : `−${c.pts.toFixed(bd.d)} ${bd.pct ? "pts" : bd.unit}`}
                  </strong>
                </div>
                <div className="cost-track">
                  <span
                    style={{
                      width:
                        ((c.pts || 0) /
                          Math.max(1e-9, ...e.costs.map((c) => c.pts || 0))) *
                          100 +
                        "%",
                    }}
                  />
                </div>
                <small>
                  {c.pts && c.bestAlt
                    ? `Without it, the best ${vocab.benchName(spec.bench)} would be ${c.bestAlt.m.name} at ${fmtB(spec.bench, c.bestAlt.cap)}; ${c.unlocks} more would qualify`
                    : c.unlocks
                      ? `${c.unlocks} more would qualify without it`
                      : "Removing it changes nothing"}
                </small>
              </div>
            ))}
          </div>
          <div className="near-misses">
            <div className="eyebrow">Near misses</div>
            {decision.nearMisses.slice(0, 4).map((n, i) => (
              <div key={n.row.m.id}>
                <strong>{n.row.m.name}</strong>
                <small>{n.why}</small>
                <button onClick={() => onRelax(i)}>
                  {n.relaxed ? vocab.relaxLabel(n.relaxed) : "Drop condition"}
                </button>
              </div>
            ))}
            {!decision.nearMisses.length && (
              <small>No model is one condition away.</small>
            )}
          </div>
          <label className="why-not">
            Why not…
            <select
              aria-label="Why not"
              value={whyNot}
              onChange={(ev) => setWhyNot(ev.target.value)}
            >
              <option value="">Choose a model</option>
              {e.rows.map(({ m }) => (
                <option key={m.id} value={m.id}>
                  {m.name} · {m.labName}
                </option>
              ))}
            </select>
          </label>
          {compare && (
            <p>
              {compare.m.name}: {status(compare)}
              {boardRanked && compare.rank && !tied(compare) ? " · #" + compare.rank : ""}. {reason(compare)}{" "}
              {boardRanked && compare.rank &&
                `${vocab.benchName(spec.bench)}: ${fmtB(spec.bench, compare.cap)}; ${money(compare.cost)} per task; ${compare.tps ?? "unknown"} tok/s.`}
            </p>
          )}
        </div>
      </div>
      <div className="offerings">
        <div className="eyebrow">Offerings for {m.name}</div>
        <p className="formula">
          $/task = {num(spec.tokIn)} × {per1M(o.in)}/1M + {num(spec.tokOut)} ×{" "}
          {per1M(o.out)}/1M = {money(row.cost)}
        </p>
        <div className="table-scroll">
          <table>
            <thead>
              <tr>
                {[
                  "Provider",
                  "Regions",
                  "In $/1M",
                  "Out $/1M",
                  "$ per task",
                  "First token",
                  "Tok/s",
                  "Retention",
                  "Against your conditions",
                ].map((t) => (
                  <th key={t}>{t}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {row.offs.map((off) => (
                <tr
                  key={off.o.id}
                  className={off === row.best ? "selected" : ""}
                >
                  <td>
                    {off.o.provider}
                    {off === row.best && <small>· used for ranking</small>}
                  </td>
                  <td>{off.o.regions?.join(", ") || "not stated"}</td>
                  <td>{per1M(off.o.in)}{priceNote(off.o.inVerified)}</td>
                  <td>{per1M(off.o.out)}{priceNote(off.o.outVerified)}</td>
                  <td>{money(off.cost)}</td>
                  <td>
                    {off.o.ttft === null ? "unknown" : off.o.ttft + " ms"}
                  </td>
                  <td>{off.o.tps ?? "unknown"}</td>
                  <td>
                    {off.o.ret === null
                      ? "not published"
                      : off.o.ret === "contract"
                        ? "0 d with enterprise contract"
                        : off.o.ret + " days"}
                  </td>
                  <td>
                    {off.s === 1
                      ? "Qualifies"
                      : off.s === 0
                        ? "May qualify"
                        : "Excluded"}
                    <small>
                      {off.t
                        .filter((t) => t.s !== 1)
                        .map((t) => t.why)
                        .filter(Boolean)
                        .join("; ")}
                    </small>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  );
}
