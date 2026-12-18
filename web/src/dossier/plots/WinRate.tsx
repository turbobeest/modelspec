import type { DossierCtx } from '../context';
import { winProbability } from '../data/extras';
import { tied } from '../data/rank';
import { score } from '../data/scores';
import type { Model } from '../data/types';
import { monthYear } from '../lib/format';
import { DIVERGING, inkOn, ramp } from '../plot/color';
import type { BodyProps, PlotDef } from '../plot/def';
import { AxisLines, Txt, Watermark } from '../plot/prims';
import { C } from '../plot/theme';
import { HitLayer, useHovered } from '../plot/ui';
import { look } from './shared';

const elo = (m: Model) => {
  const s = score(m.slug, 'arena_text');
  return s.state === 'measured' ? s.value : 0;
};

const ordered = (ctx: DossierCtx) => [...ctx.listed].sort((a, b) => elo(b) - elo(a));
const SPAN = 0.3;

function Body({ ctx, w, h }: BodyProps) {
  const hover = useHovered();
  const models = ordered(ctx);
  const n = models.length;
  const small = w < 560;
  const left = small ? 92 : 142;
  const top = small ? 70 : 84;
  const box = { x: left, y: top, w: w - left - (small ? 4 : 46), h: h - top - 4 };
  const cw = box.w / n;
  const ch = box.h / n;
  const fi = models.findIndex((m) => m.slug === ctx.focus.slug);
  const cell = (r: number, c: number) => winProbability(elo(models[r]), elo(models[c]));
  const nameColor = (m: Model) => (look(ctx, m).role === 'focus' ? C.focus : look(ctx, m).role === 'rival' ? C.ink : hover === m.slug ? C.ink : C.ink3);
  const size = Math.min(11, ch * 0.72);
  return (
    <g>
      {models.map((row, r) =>
        models.map((col, c) => (
          <rect key={`${row.slug}:${col.slug}`} x={box.x + c * cw + 0.5} y={box.y + r * ch + 0.5} width={Math.max(0, cw - 1)} height={Math.max(0, ch - 1)} fill={r === c ? '#0A0F19' : ramp(DIVERGING, 0.5 + (cell(r, c) - 0.5) / (2 * SPAN))} />
        )),
      )}
      <Watermark {...box} over />
      {models.map((m, i) => {
        const l = look(ctx, m);
        const weight = l.role === 'focus' ? 700 : l.role === 'rival' ? 600 : 400;
        const cx = box.x + (i + 0.5) * cw;
        return (
          <g key={m.slug}>
            <Txt x={box.x - 8} y={box.y + (i + 0.5) * ch + size * 0.36} anchor="end" size={size} weight={weight} fill={nameColor(m)} narrow={small}>
              {m.short}
            </Txt>
            <Txt x={cx + 3} y={box.y - 7} size={Math.min(10.5, cw * 0.62)} rotate={-48} weight={weight} fill={nameColor(m)} narrow>
              {m.short}
            </Txt>
            {!small && (
              <Txt x={w} y={box.y + (i + 0.5) * ch + size * 0.36} anchor="end" mono size={Math.min(10.5, size)} fill={l.role === 'focus' ? C.ink : C.ink3}>
                {elo(m)}
              </Txt>
            )}
          </g>
        );
      })}
      {!small && (
        <Txt x={w} y={box.y - 8} anchor="end" size={10.5} weight={600} fill={C.ink2}>
          Elo
        </Txt>
      )}
      {cw >= 19 &&
        models.map((m, i) =>
          i === fi ? null : (
            <g key={m.slug}>
              <Txt x={box.x + (i + 0.5) * cw} y={box.y + (fi + 0.5) * ch + size * 0.36} anchor="middle" mono size={Math.min(10.5, size)} weight={600} fill={inkOn(ramp(DIVERGING, 0.5 + (cell(fi, i) - 0.5) / (2 * SPAN)))}>
                {Math.round(cell(fi, i) * 100)}
              </Txt>
              <Txt x={box.x + (fi + 0.5) * cw} y={box.y + (i + 0.5) * ch + size * 0.36} anchor="middle" mono size={Math.min(10.5, size)} fill={inkOn(ramp(DIVERGING, 0.5 + (cell(i, fi) - 0.5) / (2 * SPAN)))}>
                {Math.round(cell(i, fi) * 100)}
              </Txt>
            </g>
          ),
        )}
      <rect x={box.x} y={box.y + fi * ch} width={box.w} height={ch} fill="none" stroke={C.focus} strokeWidth={1.8} />
      <rect x={box.x + fi * cw} y={box.y} width={cw} height={box.h} fill="none" stroke={C.focus} strokeWidth={1.2} strokeOpacity={0.6} />
      <AxisLines box={box} />
      <HitLayer
        label="Chance that the row model wins against the column model"
        area={box}
        hits={models.flatMap((row, r) =>
          models.map((col, c) => ({
            key: `${r}:${c}`,
            slug: row.slug,
            x: box.x + c * cw,
            y: box.y + r * ch,
            w: cw,
            h: ch,
            tip:
              r === c
                ? { title: row.name, rows: [{ k: 'Elo', v: String(elo(row)) }] }
                : { title: `${row.short} against ${col.short}`, rows: [{ k: `${row.short} wins`, v: `${Math.round(cell(r, c) * 100)}%` }, { k: 'Elo', v: `${elo(row)} and ${elo(col)}` }], note: Math.abs(cell(r, c) - 0.5) < 0.02 ? 'Close to an even match.' : undefined },
          })),
        )}
      />
    </g>
  );
}

/** A pairing counts as a win or a loss only when the Elo gap is outside its interval. */
const summary = (ctx: DossierCtx) => {
  const mine = score(ctx.focus.slug, 'arena_text');
  const gaps = ctx.listed
    .filter((m) => m.slug !== ctx.focus.slug)
    .map((m) => {
      const s = score(m.slug, 'arena_text');
      return mine.state === 'measured' && s.state === 'measured' && !tied(mine, s) ? Math.sign(mine.value - s.value) : 0;
    });
  return { wins: gaps.filter((g) => g > 0).length, even: gaps.filter((g) => g === 0).length, of: gaps.length };
};

export const winRate: PlotDef = {
  id: 'winrate',
  tab: 'rank',
  label: 'Win-rate heatmap',
  title: (ctx) => {
    const { wins, even, of } = summary(ctx);
    return `${ctx.focus.short} is favored in ${wins} of ${of} head-to-head pairings${even ? ` and too close to call in ${even}` : ''}`;
  },
  subtitle: () => 'Chance in percent that people prefer the row model over the column model. Both the chance and the Elo rating come from Arena text votes.',
  credits: () => ['arena_text'],
  legend: (ctx) => [
    { kind: 'ramp', label: 'Row model wins', stops: [...DIVERGING], ends: ['20%', '80%'] },
    { kind: 'focus', label: `${ctx.focus.short} row and column` },
  ],
  minWidth: 760,
  height: (_, ctx) => 88 + Math.max(380, Math.min(ctx.listed.length * 19.5, 600)),
  Body,
  table: (ctx) => ({
    head: ['Opponent', 'Released', 'Elo', `${ctx.focus.short} wins`],
    rows: ordered(ctx)
      .filter((m) => m.slug !== ctx.focus.slug)
      .map((m) => [m.name, monthYear(m.released), String(elo(m)), `${Math.round(winProbability(elo(ctx.focus), elo(m)) * 100)}%`]),
  }),
};
