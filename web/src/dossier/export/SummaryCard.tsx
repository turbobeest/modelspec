import { useId } from 'react';
import type { DossierCtx } from '../context';
import { standingLine, SYNOPSIS } from '../data/copy';
import { DOSSIERS } from '../data/facts';
import { LABS, type SampleSlug } from '../data/models';
import { day, pm, price, rankSpan, usd } from '../lib/format';
import type { PlotDef } from '../plot/def';
import { creditHeight, Credits, epochLabel, FrameFooter, layoutLegend, Legend } from '../plot/Frame';
import { textWidth, wrap } from '../plot/measure';
import { MonogramMark, Txt, Watermark, WatermarkDefs } from '../plot/prims';
import { C } from '../plot/theme';
import { PlotUiContext } from '../plot/ui';
import { bodyScale } from './fit';

interface Spec {
  label: string;
  value: string;
  missing?: boolean;
}

function topSpecs(ctx: DossierCtx): Spec[] {
  const { me, focus } = ctx;
  const facts = new Map(DOSSIERS[focus.slug as SampleSlug].specs.map((s) => [s.id, s]));
  const fact = (id: string, label: string): Spec => {
    const f = facts.get(id)!;
    return { label, value: f.value, missing: f.state !== 'verified' };
  };
  return [
    { label: 'Composite rank', value: `${me.rank} of ${me.of}${me.best === me.worst ? '' : `, range ${rankSpan(me.best, me.worst)}`}` },
    { label: 'Composite', value: `${me.value.toFixed(1)} ${pm(me.ci)}` },
    { label: 'Input / output per 1M', value: `${price(focus.price.in)} / ${price(focus.price.out)}` },
    { label: 'Blended per 1M', value: usd(me.blended) },
    fact('context', 'Context window'),
    fact('output', 'Max output'),
    fact('licence', 'Commercial use'),
    fact('eu', 'EU data residency'),
  ];
}

/** One image with the pitch, a plot, the main specs and every credit. */
export function SummaryCard({ ctx, def, variant, width, height }: { ctx: DossierCtx; def: PlotDef; variant: string; width: number; height: number }) {
  const uid = useId().replace(/[^a-zA-Z0-9]/g, '');
  const { focus } = ctx;
  const pad = 30;
  const leftW = 372;
  const right = { x: pad + leftW + 34, w: width - pad * 2 - leftW - 34 };

  const credits = def.credits(ctx, variant);
  const footerY = height - 41;
  const creditsY = footerY - creditHeight(credits.length, width - pad * 2, 6) - 3;

  const pitch = SYNOPSIS[focus.slug as SampleSlug](ctx).map((s) => wrap(s, leftW, 14.5));
  const specs = topSpecs(ctx);
  const specTop = creditsY - 12 - 4 * 37;
  const standing = wrap(standingLine(ctx), leftW, 12.5);

  const title = wrap(def.title(ctx, variant), right.w - 168, 17, 600);
  const legend = def.legend(ctx, variant);
  const legendY = pad + 6 + title.length * 20.5;
  const bodyY = legendY + layoutLegend(legend, right.w).rows * 18 + 9;
  const bodyH = creditsY - 14 - bodyY;
  const scale = bodyScale(def, ctx, right.w, bodyH);
  const { Body } = def;
  const nameSize = Math.min(33, (33 * (leftW - 68)) / textWidth(focus.name, 33, 600));

  const pitchBlocks: { p: number; top: number; lines: string[] }[] = [];
  let pitchBottom = pad + 88;
  for (let p = 0; p < pitch.length; p++) {
    const top = pitchBottom + 8;
    pitchBlocks.push({ p, top, lines: pitch[p] });
    pitchBottom = top + pitch[p].length * 20 + 2;
  }
  return (
    <PlotUiContext.Provider value={{ live: false, uid, showTip: () => {} }}>
      <svg xmlns="http://www.w3.org/2000/svg" width={width} height={height} viewBox={`0 0 ${width} ${height}`}>
        <defs>
          <WatermarkDefs uid={uid} />
        </defs>
        <rect width={width} height={height} fill={C.plot} />
        <Watermark x={0} y={0} w={width} h={height} over />
        <MonogramMark text={LABS[focus.lab].mono} x={pad} y={pad - 4} size={54} />
        <Txt x={pad + 68} y={pad + 22} size={nameSize} weight={600} fill={C.ink}>
          {focus.name}
        </Txt>
        <Txt x={pad + 68} y={pad + 44} size={12} mono fill={C.ink2}>
          {focus.id}
        </Txt>
        <Txt x={pad} y={pad + 70} size={12} fill={C.ink3}>
          {`${LABS[focus.lab].name}, released ${day(focus.released)}, ${focus.weights} weights`}
        </Txt>
        {pitchBlocks.map(({ p, top, lines }) =>
          lines.map((line, i) => (
            <Txt key={`${p}${i}`} x={pad} y={top + 14 + i * 20} size={14.5} fill={p === 0 ? C.ink : C.ink2}>
              {line}
            </Txt>
          )),
        )}
        {specTop - 18 - pitchBottom > standing.length * 17 + 8 &&
          standing.map((line, i) => (
            <Txt key={line} x={pad} y={pitchBottom + 24 + i * 17} size={12.5} fill="#8FD6F8">
              {line}
            </Txt>
          ))}
        <g>
          <line x1={pad} x2={pad + leftW} y1={specTop - 4} y2={specTop - 4} stroke={C.line} />
          {specs.map((s, i) => {
            const x = pad + (i % 2) * (leftW / 2 + 6);
            const top = specTop + Math.floor(i / 2) * 37;
            return (
              <g key={s.label}>
                <Txt x={x} y={top + 12} size={11} fill={C.ink3}>
                  {s.label}
                </Txt>
                <Txt x={x} y={top + 28} size={13.5} weight={600} mono={/^[\d$]/.test(s.value) && !/[a-z]{4}/.test(s.value)} fill={s.missing ? '#FDA4B2' : C.ink}>
                  {s.value}
                </Txt>
              </g>
            );
          })}
        </g>
        <line x1={right.x - 17} x2={right.x - 17} y1={pad - 4} y2={creditsY - 12} stroke={C.line} />
        {title.map((line, i) => (
          <Txt key={line} x={right.x} y={pad + 10 + i * 20.5} size={17} weight={600} fill={C.ink}>
            {line}
          </Txt>
        ))}
        <Txt x={right.x + right.w} y={pad + 8} anchor="end" size={12} weight={600} fill={ctx.epoch === 'plus6' ? C.human : C.ink2}>
          {epochLabel(ctx, false)}
        </Txt>
        <Txt x={right.x + right.w} y={pad + 24} anchor="end" size={10.5} mono fill={C.ink3}>
          {`${ctx.asOf}, ${ctx.listed.length} models`}
        </Txt>
        <Legend x={right.x} y={legendY} items={legend} width={right.w} uid={uid} />
        <g transform={`translate(${right.x} ${bodyY}) scale(${scale.toFixed(4)})`}>
          <Body ctx={ctx} w={right.w / scale} h={bodyH / scale} variant={variant} />
        </g>
        <Credits x={pad} y={creditsY} width={width - pad * 2} ids={credits} maxCols={6} />
        <FrameFooter x={pad} y={footerY} width={width - pad * 2} ctx={ctx} />
      </svg>
    </PlotUiContext.Provider>
  );
}
