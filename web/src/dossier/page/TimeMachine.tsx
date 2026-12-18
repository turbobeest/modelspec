import { useMemo, type KeyboardEvent } from 'react';
import type { DossierCtx } from '../context';
import { ALL } from '../data/models';
import { EPOCHS, epochDate, listedAt, PLUS6, standings, TODAY } from '../data/rank';
import { composite } from '../data/scores';
import type { EpochId, Model } from '../data/types';
import { day, monthYear } from '../lib/format';
import { useWidth } from '../plot/LivePlot';
import { clamp, linear, time } from '../plot/scale';
import { C, MONO } from '../plot/theme';
import { staircase } from '../plots/Pareto';

const useEpochRanks = (focus: Model) =>
  useMemo(
    () =>
      EPOCHS.map((e) => {
        const listed = listedAt(focus, e.id);
        const me = standings(listed).find((s) => s.model.slug === focus.slug)!;
        return { ...e, date: epochDate(focus, e.id), rank: me.rank, of: me.of };
      }),
    [focus],
  );

/** Three dates. Each button already says where the model ranks on that date. */
export function EpochSwitch({ ctx, onChange, compact = false }: { ctx: DossierCtx; onChange: (e: EpochId) => void; compact?: boolean }) {
  const ranks = useEpochRanks(ctx.focus);
  const at = ranks.findIndex((r) => r.id === ctx.epoch);
  const onKey = (e: KeyboardEvent<HTMLDivElement>) => {
    const step = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
    if (!step) return;
    e.preventDefault();
    const next = (at + step + ranks.length) % ranks.length;
    onChange(ranks[next].id);
    (e.currentTarget.querySelectorAll('button')[next] as HTMLButtonElement).focus();
  };
  return (
    <div role="radiogroup" aria-label="Time machine: the date that every plot uses" onKeyDown={onKey} className="relative grid grid-cols-3 rounded-[7px] border border-line2 bg-plot p-[3px]">
      <span
        aria-hidden
        className="absolute inset-y-[3px] left-[3px] rounded-[5px] bg-[#1b2942] shadow-[inset_0_0_0_1px_#33506f] transition-transform duration-300 ease-out motion-reduce:transition-none"
        style={{ width: 'calc((100% - 6px) / 3)', transform: `translateX(${at * 100}%)` }}
      />
      {ranks.map((r) => {
        const on = r.id === ctx.epoch;
        return (
          <button
            key={r.id}
            type="button"
            role="radio"
            aria-checked={on}
            tabIndex={on ? 0 : -1}
            onClick={() => onChange(r.id)}
            className={`relative flex flex-col items-center rounded-[5px] px-1.5 text-center ${compact ? 'py-0.5' : 'py-1.5'} ${on ? 'text-ink' : 'text-ink3 hover:text-ink2'}`}
          >
            <span className={`flex items-center gap-1.5 whitespace-nowrap font-semibold ${compact ? 'text-[12px]' : 'text-[13.5px]'}`}>
              {r.id === 'today' && <span aria-hidden className="pulse h-1.5 w-1.5 rounded-full bg-good" />}
              {r.label}
            </span>
            <span className={`num whitespace-nowrap ${compact ? 'text-[10.5px]' : 'text-[11.5px]'} ${on ? 'text-[#8fd6f8]' : ''}`}>
              {compact ? `${r.rank} of ${r.of}` : `rank ${r.rank} of ${r.of}`}
            </span>
          </button>
        );
      })}
    </div>
  );
}

const FROM = '2025-01-01';
const TO = '2027-07-10';

/** Every release as a line, as tall as its composite. The playhead shows which of them are listed. */
export function ReleaseRug({ ctx }: { ctx: DossierCtx }) {
  const [ref, width] = useWidth<HTMLDivElement>();
  const h = 88;
  const base = h - 19;
  const x = linear([time(FROM), time(TO)], [6, Math.max(60, width - 6)]);
  const y = linear([44, 99], [base - 6, 20]);
  const points = useMemo(() => ALL.map((m) => ({ m, value: composite(m.slug).value })).sort((a, b) => a.m.released.localeCompare(b.m.released) || b.value - a.value), []);
  const best: { x: number; y: number }[] = [];
  let top = 0;
  for (const p of points)
    if (p.value > top) {
      top = p.value;
      best.push({ x: x(time(p.m.released)), y: y(p.value) });
    }
  const head = x(time(ctx.asOf));
  const label = day(ctx.asOf);
  const labelX = clamp(head, 40, Math.max(40, width - 40));
  return (
    <div ref={ref} className="live">
      {width > 0 && (
        <svg width={width} height={h} role="img" aria-label={`Release timeline. ${ctx.listed.length} models are listed on ${label}.`} style={{ display: 'block' }}>
          <defs>
            <clipPath id="rug-past">
              <rect x={0} y={0} height={h} style={{ width: head, transition: 'width 620ms cubic-bezier(0.22, 0.8, 0.24, 1)' }} />
            </clipPath>
          </defs>
          <rect x={x(time(TODAY))} y={18} width={x(time(PLUS6)) - x(time(TODAY))} height={base - 18} fill={C.ink} fillOpacity={0.035} />
          {width > 480 && (
            <text x={(x(time(TODAY)) + x(time(PLUS6))) / 2} y={base - 5} textAnchor="middle" fontSize={10} fill={C.mute}>
              simulated
            </text>
          )}
          {points.map(({ m, value }) => {
            const px = x(time(m.released));
            const isFocus = m.slug === ctx.focus.slug;
            const listed = ctx.listedSlugs.has(m.slug);
            return (
              <g key={m.slug} className="fade" opacity={listed ? 1 : 0.16}>
                <line x1={px} x2={px} y1={base} y2={y(value)} stroke={isFocus ? C.focus : m.simulated ? '#94A3B8' : C.mute} strokeWidth={isFocus ? 2.4 : 1.3} strokeDasharray={m.simulated ? '2 2' : undefined} />
                <circle cx={px} cy={y(value)} r={isFocus ? 4.6 : 2.2} fill={isFocus ? C.focus : m.simulated ? C.page : '#94A3B8'} stroke={m.simulated ? '#94A3B8' : C.page} strokeWidth={isFocus ? 1.5 : 1} />
              </g>
            );
          })}
          <g clipPath="url(#rug-past)">
            <path d={staircase(best, width)} fill="none" stroke={C.good} strokeWidth={1.8} strokeLinejoin="round" />
          </g>
          <line x1={2} x2={width - 2} y1={base} y2={base} stroke={C.axisX} strokeWidth={2} opacity={0.9} />
          {['2025-01', '2025-07', '2026-01', '2026-07', '2027-01', '2027-07'].map((d) => (
            <text key={d} x={x(time(d))} y={h - 5} textAnchor={d === '2025-01' ? 'start' : d === '2027-07' ? 'end' : 'middle'} fontSize={10} fontFamily={MONO} fill={C.ink3}>
              {d.endsWith('01') ? d.slice(0, 4) : monthYear(d).slice(0, 3)}
            </text>
          ))}
          <g className="mv" style={{ transform: `translate(${head}px, 0px)` }}>
            <line y1={16} y2={base + 3} stroke={C.ink} strokeWidth={1.4} />
            <path d="M-4 15h8l-4 5Z" fill={C.ink} />
          </g>
          <g className="mv" style={{ transform: `translate(${labelX}px, 0px)` }}>
            <text y={11} textAnchor="middle" fontSize={11} fontWeight={600} fontFamily={MONO} fill={C.ink}>
              {label}
            </text>
          </g>
        </svg>
      )}
    </div>
  );
}
