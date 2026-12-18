import type { DossierCtx } from '../context';
import { day, list, ordinal, price, word } from '../lib/format';
import { CATEGORIES } from './benchmarks';
import type { SampleSlug } from './models';
import { place } from './rank';
import { blended, categoryIndex, score } from './scores';
import type { CategoryId } from './types';

function rankOn(ctx: DossierCtx, benchId: string) {
  const entries = ctx.listed.flatMap((m) => {
    const s = score(m.slug, benchId);
    return s.state === 'measured' ? [{ slug: m.slug, value: s.value, ci: s.ci }] : [];
  });
  return place(entries, ctx.focus.slug);
}

export function categoryPlace(ctx: DossierCtx, category: CategoryId) {
  return place(
    ctx.listed.map((m) => ({ slug: m.slug, ...categoryIndex(m.slug, category) })),
    ctx.focus.slug,
  )!;
}

export function extremes(ctx: DossierCtx) {
  const ranked = CATEGORIES.map((c) => ({ ...c, place: categoryPlace(ctx, c.id) })).sort((a, b) => a.place.rank - b.place.rank);
  return { best: ranked[0], worst: ranked[ranked.length - 1] };
}

const onBench = (ctx: DossierCtx, benchId: string, name: string) => {
  const p = rankOn(ctx, benchId);
  return p ? `${ordinal(p.rank)} of ${p.of} on ${name}` : `unverified on ${name}`;
};

const gap = (ctx: DossierCtx, slug: string) => (ctx.standings.find((s) => s.model.slug === slug)?.value ?? 0) - ctx.me.value;
const times = (ratio: number) => (ratio.toFixed(1) === '2.0' ? 'twice' : `${Number(ratio.toFixed(1))} times`);

/** Price against the pinned rival closest in composite, or against the whole field when no pinned rival is cheaper. */
function priceLine(ctx: DossierCtx): { dearer: boolean; text: string } {
  const mine = blended(ctx.focus);
  const near = [...ctx.rivals].sort((a, b) => Math.abs(gap(ctx, a.model.slug)) - Math.abs(gap(ctx, b.model.slug)))[0]?.model;
  const ratio = near ? mine / blended(near) : 1;
  if (near && ratio > 1.15) return { dearer: true, text: `It costs ${times(ratio)} as much as ${near.short} per blended 1M tokens` };
  if (!ctx.listed.some((m) => blended(m) > mine)) return { dearer: true, text: `At ${price(mine)} per blended 1M tokens, no listed model costs more` };
  if (near && ratio < 0.87) return { dearer: false, text: `${near.short} costs ${times(1 / ratio)} as much per blended 1M tokens` };
  return { dearer: false, text: `The blended price is ${price(mine)} per 1M tokens` };
}

/** What the evidence says about the focus model's place. It changes with the time machine. */
export function standingLine(ctx: DossierCtx): string {
  const { me, tied, focus } = ctx;
  if (!tied.length)
    return me.rank === 1
      ? `No listed model is tied with ${focus.short} on the composite, so first place is clear.`
      : `No listed model is tied with ${focus.short} on the composite. It holds ${ordinal(me.rank)} place on its own.`;
  return `The evidence does not separate ${focus.short} from ${list(
    tied.map((t) => t.model.short),
    'or',
  )} on the composite, so the choice between them is yours.`;
}

const Word = (n: number) => word(n).replace(/^./, (c) => c.toUpperCase());

/** What changed in the listings since the focus model came out. */
export function shiftLine(ctx: DossierCtx): string {
  const { focus, me, standings } = ctx;
  if (ctx.epoch === 'launch') return `On ${day(focus.released)}, ${ctx.listed.length} models were listed and ${focus.short} ranked ${ordinal(me.rank)}.`;
  const newer = standings.filter((s) => s.model.released > focus.released);
  if (!newer.length) return `No model has been listed since ${focus.short}.`;
  const above = newer.filter((s) => s.value > me.value).length;
  const simulated = newer.filter((s) => s.model.simulated).length;
  const extra = simulated ? `, ${word(simulated)} of them simulated` : '';
  const ranks = above === 0 ? 'None ranks above it.' : above === newer.length ? `${above === 1 ? 'It ranks' : 'All rank'} above it.` : `${Word(above)} ${above === 1 ? 'ranks' : 'rank'} above it.`;
  return `${Word(newer.length)} ${newer.length === 1 ? 'model was' : 'models were'} listed after ${focus.short}${extra}. ${ranks}`;
}

export const SYNOPSIS: Record<SampleSlug, (ctx: DossierCtx) => string[]> = {
  'claude-opus-5-5': (ctx) => {
    const { worst } = extremes(ctx);
    const cost = priceLine(ctx);
    const weak = `${ordinal(worst.place.rank)} of ${worst.place.of}`;
    const category = worst.label.toLowerCase();
    return [
      `Claude Opus 5.5 is best at long coding and agent work: ${onBench(ctx, 'swe_pro', 'SWE-bench Pro')} and ${onBench(ctx, 'terminal', 'Terminal-Bench 4.1')}.`,
      cost.dearer ? `There are two catches. ${cost.text}, and ${category} is its weakest category at ${weak}.` : `The catch is ${category}, its weakest category at ${weak}. ${cost.text}.`,
    ];
  },
  'claude-fable-5-2': (ctx) => {
    const safe = rankOn(ctx, 'xstest');
    return [
      `Claude Fable 5.2 is best at hard reasoning and long agent runs: ${onBench(ctx, 'hle', "Humanity's Last Exam")} and ${onBench(ctx, 'browsecomp', 'BrowseComp')}.`,
      `The catch is price and caution. ${priceLine(ctx).text}${safe ? `, and Fable 5.2 ranks ${ordinal(safe.rank)} of ${safe.of} at answering safe prompts that look risky` : ''}.`,
    ];
  },
  'deepseek-v4': (ctx) => {
    const { worst } = extremes(ctx);
    return [
      `DeepSeek V4 brings strong math and coding to a low price, with open weights you can host yourself: ${onBench(ctx, 'frontiermath', 'FrontierMath')} and ${onBench(ctx, 'lcb_pro', 'LiveCodeBench Pro')}.`,
      `The catch is scope. It reads text only, ${worst.label.toLowerCase()} is its weakest category at ${ordinal(worst.place.rank)} of ${worst.place.of}, and DeepSeek does not say how long it keeps API data.`,
    ];
  },
};

export interface Editorial {
  headline: string;
  body: string;
  advice: string;
  date: string;
}

export const EDITORIAL: Record<SampleSlug, Editorial> = {
  'claude-opus-5-5': {
    headline: 'Steady on big refactors, wordy on small edits',
    body: 'Across refactors that touch ten or more files, Opus 5.5 kept names and call signatures consistent to the last file. On two-line fixes it restated the plan and rewrote comments nobody had asked about.',
    advice: 'For short edits, ask for the diff only and set a low output limit.',
    date: '2026-12-15',
  },
  'claude-fable-5-2': {
    headline: 'Give it the whole problem, not one step',
    body: 'Fable 5.2 did its best work when it got the goal, the limits and the files in one message. Fed one small step at a time, it rechecked settled decisions, and the slow first token added up.',
    advice: 'Use it for work you would hand to a senior engineer. Send quick lookups to a faster model.',
    date: '2026-12-14',
  },
  'deepseek-v4': {
    headline: 'Cheap enough to check its own work',
    body: 'DeepSeek V4 made up function names more often than the closed models near it. A second pass that ran the tests caught many of them, and two passes still cost less than one pass from most rivals.',
    advice: "Read your host's data terms before you send customer data. The hosts differ.",
    date: '2026-12-12',
  },
};
