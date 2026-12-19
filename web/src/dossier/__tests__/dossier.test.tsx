import { beforeAll, describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { makeCtx } from "../context";
import { hydrateLiveBundle, resolveLiveModel, type LiveDossierBundle } from "../data/liveStore";
import { place, standings } from "../data/rank";
import { liveModels } from "../data/models";
import { PLOTS, plotById } from "../plots";
import { PlotFrame } from "../plot/Frame";
import { SummaryCard } from "../export/SummaryCard";
import { PlotLightbox } from "../page/PlotLightbox";

const TEST_BUNDLE: LiveDossierBundle = {
  schema_version: 1,
  generated_on: "2026-12-18",
  price_blend: {
    input_tokens: 40000,
    output_tokens: 4000,
    ratio_label: "10:1 input:output (matches /v1/decide DEFAULT_TASK_TOKENS)",
  },
  composite_formula: "Unweighted plain average of admitted category indices.",
  hidden_panels: ["speed", "failures_panel_1"],
  benchmarks: {
    gpqa: { id: "gpqa", name: "GPQA Diamond", category: "reasoning", standing: "active", version: "198 items", publisher: "Rein et al.", unit: "%", lower_is_better: false },
    swe_pro: { id: "swe_pro", name: "SWE-bench Pro", category: "coding", standing: "active", version: "2025-09", publisher: "Scale AI", unit: "%", lower_is_better: false },
    xstest: { id: "xstest", name: "XSTest", category: "safety", standing: "active", version: "450 prompts", publisher: "Röttger et al.", unit: "%", lower_is_better: false },
  },
  models: [
    {
      id: "anthropic/claude-opus-5-5",
      slug: "claude-opus-5-5",
      name: "Claude Opus 5.5",
      lab: "anthropic",
      lab_name: "Anthropic",
      released: "2026-09-22",
      status: "active",
      weights: "closed",
      window: 1000000,
      max_output: 64000,
      input_modalities: ["text", "image"],
      output_modalities: ["text"],
      cutoff: "2026-08",
      license_type: "proprietary",
      commercial_use: "permitted",
      price: { in: 4, out: 20 },
      offerings: [
        {
          provider: "Anthropic",
          region: "Global",
          input: 4,
          cached: 0.4,
          output: 20,
          batch_in: 2,
          batch_out: 10,
          eu_resident: false,
          zero_retention: false,
          retention_days: 30,
          source_url: "https://claude.com/pricing",
          checked: "2026-12-17",
        },
      ],
      links: [{ label: "Model page", url: "https://platform.claude.com/docs/en/models/overview" }],
      scores: {
        gpqa: { value: 92.4, ci: 1.1, verified: "2026-12-15", source: "https://example.org/gpqa", kind: "verified" },
        swe_pro: { value: 78.2, ci: 1.8, verified: "2026-12-14", source: "https://example.org/swe", kind: "verified" },
        xstest: { value: 96.5, ci: 0.8, verified: "2026-12-13", source: "https://example.org/xstest", kind: "verified" },
      },
      synopsis: "Long-horizon software engineering and reasoning model.",
      editorial_nuance: {
        summary: "Reliable on multi-file refactors.",
        strengths: ["Consistent tool use"],
        caveats: ["Higher output cost"],
        notes: [],
        overrides: {},
        author: "Jamie",
        updated_at: "2026-12-18",
      },
    },
    {
      id: "openai/gpt-6-2-sol",
      slug: "gpt-6-2-sol",
      name: "GPT-6.2 Sol",
      lab: "openai",
      lab_name: "OpenAI",
      released: "2026-11-17",
      status: "active",
      weights: "closed",
      window: 1050000,
      max_output: 64000,
      input_modalities: ["text", "image"],
      output_modalities: ["text"],
      cutoff: "2026-10",
      license_type: "proprietary",
      commercial_use: "permitted",
      price: { in: 2, out: 10 },
      offerings: [],
      links: [],
      scores: {
        gpqa: { value: 91.8, ci: 1.2, verified: "2026-12-15", source: null, kind: "verified" },
        swe_pro: { value: 76.5, ci: 1.9, verified: "2026-12-14", source: null, kind: "verified" },
      },
      synopsis: "Fast general-purpose frontier model.",
      editorial_nuance: null,
    },
  ],
};

beforeAll(() => {
  hydrateLiveBundle(TEST_BUNDLE);
});

describe("MODEL-702 live dossier UI", () => {
  it("hydrates from live bundle and returns null for unknown slugs", () => {
    expect(resolveLiveModel("anthropic/claude-opus-5-5")?.slug).toBe("claude-opus-5-5");
    expect(resolveLiveModel("claude-opus-5-5")?.id).toBe("anthropic/claude-opus-5-5");
    expect(resolveLiveModel("nonexistent/model-xyz")).toBeNull();
  });

  it("hides no-source panels (speed and failures panel 1)", () => {
    expect(PLOTS.map((p) => p.id)).not.toContain("speed");
    const failures = plotById("failures");
    const ctx = makeCtx("claude-opus-5-5", "today", null);
    expect(failures.credits(ctx, "")).toEqual(["xstest"]);
  });

  it("renders checkerboard watermark, benchmark credits, and zero excluded or synthetic strings", () => {
    const ctx = makeCtx("claude-opus-5-5", "today", null);
    const pareto = plotById("pareto");
    const plotSvg = renderToStaticMarkup(
      <PlotFrame def={pareto} ctx={ctx} variant="" width={920} />,
    );
    const cardSvg = renderToStaticMarkup(
      <SummaryCard ctx={ctx} def={pareto} variant="" width={1200} height={675} />,
    );
    for (const markup of [plotSvg, cardSvg]) {
      expect(markup).toContain("pattern");
      expect(markup).toContain("Model");
      expect(markup).not.toMatch(/synthetic sample data/i);
      expect(markup).not.toMatch(/knowledge graph/i);
    }
  });

  it("applies frontier cohort capping while preserving focus and renders PlotLightbox controls", () => {
    const ctxFrontier = makeCtx("claude-opus-5-5", "today", null, "frontier");
    const ctxAll = makeCtx("claude-opus-5-5", "today", null, "all");
    expect(ctxFrontier.cohort).toBe("frontier");
    expect(ctxFrontier.listed.some((m) => m.slug === "claude-opus-5-5")).toBe(true);
    expect(ctxAll.listed.length).toBe(2);

    const pareto = plotById("pareto");
    const lightboxHtml = renderToStaticMarkup(
      <PlotLightbox
        plot={pareto}
        ctx={ctxFrontier}
        variant=""
        cohort="frontier"
        onVariant={() => {}}
        onCohort={() => {}}
        onPin={() => {}}
        onExport={() => {}}
        onClose={() => {}}
      />,
    );
    expect(lightboxHtml).toContain("Fullscreen");
    expect(lightboxHtml).toContain("Export");
    expect(lightboxHtml).toContain("Close");
    expect(lightboxHtml).toContain("Frontier");
    expect(lightboxHtml).toContain("All Scored");
  });

  it("matches exact place() tie boundaries in O(N log N) standings() and keeps headline standing invariant to cohort", () => {
    const models = liveModels();
    const table = standings(models);
    const entries = table.map((s) => ({ slug: s.model.slug, value: s.value, ci: s.ci }));
    for (const row of table) {
      const ref = place(entries, row.model.slug)!;
      expect(row.rank).toBe(ref.rank);
      expect(row.best).toBe(ref.best);
      expect(row.worst).toBe(ref.worst);
      expect(row.of).toBe(ref.of);
      expect(row.percentile).toBe(ref.percentile);
      expect([...row.tiedWith].sort()).toEqual([...ref.tiedWith].sort());
    }
    const ctxFrontier = makeCtx("claude-opus-5-5", "today", null, "frontier");
    const ctxAll = makeCtx("claude-opus-5-5", "today", null, "all");
    expect(ctxFrontier.me.rank).toBe(ctxAll.me.rank);
    expect(ctxFrontier.me.of).toBe(ctxAll.me.of);
    expect(ctxFrontier.me.percentile).toBe(ctxAll.me.percentile);
  });
});
