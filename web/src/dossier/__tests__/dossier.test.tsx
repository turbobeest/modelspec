import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { makeCtx } from "../context";
import { PLOTS, plotById } from "../plots";
import { PlotFrame } from "../plot/Frame";
import { SummaryCard } from "../export/SummaryCard";

describe("MODEL-702 dossier UI", () => {
  it("hides no-source panels (speed and failures panel 1)", () => {
    expect(PLOTS.map((p) => p.id)).not.toContain("speed");
    const failures = plotById("failures");
    const ctx = makeCtx("claude-opus-5-5", "today", null);
    expect(failures.credits(ctx, "")).toEqual(["xstest"]);
  });

  it("renders checkerboard watermark, benchmark credits, and zero banned or synthetic strings", () => {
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
      expect(markup).not.toMatch(/artificial\s*analysis/i);
      expect(markup).not.toMatch(/\bzapier\b/i);
      expect(markup).not.toMatch(/knowledge graph/i);
    }
  });
});
