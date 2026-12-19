import { useEffect, useRef, useState } from 'react';
import { rivalOf, type DossierCtx, type Pins } from '../context';
import { coverage, speedRows } from '../data/extras';
import type { Standing } from '../data/rank';
import { list, pm, usd } from '../lib/format';
import { setHovered, useHoveredAnywhere } from '../plot/ui';
import { look } from '../plots/shared';
import { Icon, ModelGlyph } from './bits';

/** Click a model to compare it. With three rivals chosen, a new one replaces the oldest choice. */
export interface PinState {
  pins: Pins;
  /** Slots, oldest choice first. */
  age: number[];
}

export function togglePin(state: PinState, slug: string): PinState {
  const at = state.pins.indexOf(slug);
  if (at >= 0) return { pins: state.pins.map((s, i) => (i === at ? null : s)), age: [at, ...state.age.filter((s) => s !== at)] };
  const free = state.pins.indexOf(null);
  const slot = free >= 0 ? free : state.age[0];
  return { pins: state.pins.map((s, i) => (i === slot ? slug : s)), age: [...state.age.filter((s) => s !== slot), slot] };
}

function Row({ ctx, s, onPin }: { ctx: DossierCtx; s: Standing; onPin: (slug: string) => void }) {
  const hover = useHoveredAnywhere();
  const { model: m } = s;
  const l = look(ctx, m);
  const isFocus = m.slug === ctx.focus.slug;
  const rival = rivalOf(ctx, m.slug);
  const isTied = ctx.tiedSlugs.has(m.slug);
  return (
    <li data-focus={isFocus || undefined}>
      <button
        type="button"
        disabled={isFocus}
        aria-pressed={isFocus ? undefined : !!rival}
        title={isFocus ? undefined : rival ? `Stop comparing ${m.name}` : `Compare with ${m.name}`}
        onClick={() => onPin(m.slug)}
        onPointerEnter={() => setHovered(m.slug)}
        onPointerLeave={() => setHovered(null)}
        onFocus={() => setHovered(m.slug)}
        onBlur={() => setHovered(null)}
        className={`grid w-full cursor-pointer grid-cols-[22px_16px_minmax(0,1fr)_auto_52px] items-center gap-x-1.5 border-l-2 py-[3px] pl-2 pr-3 text-left text-[12.5px] disabled:cursor-default ${
          isFocus ? 'border-focus bg-focus/10' : isTied ? 'border-focus/60' : 'border-transparent'
        } ${hover === m.slug && !isFocus ? 'bg-raised' : ''}`}
      >
        <span className="num text-right text-[11px] text-ink3">{s.rank}</span>
        <ModelGlyph shape={l.shape} color={l.color} ring={isFocus} hollow={l.hollow} size={14} />
        <span className={`truncate ${isFocus ? 'font-semibold text-ink' : rival ? 'font-medium text-ink' : isTied ? 'text-ink2' : 'text-ink3'}`}>{m.short}</span>
        <span className={`num whitespace-nowrap text-right text-[11px] ${isFocus || rival ? 'text-ink' : 'text-ink2'}`}>
          {s.value.toFixed(1)}
          <span className="text-ink3"> {pm(s.ci)}</span>
        </span>
        <span className="num text-right text-[11px] text-ink3">{usd(s.blended)}</span>
      </button>
    </li>
  );
}

const BREAKERS = [
  { id: 'cheapest', label: 'Price', unit: 'blended' },
  { id: 'fastest', label: 'Speed', unit: 'tokens/s' },
  { id: 'open', label: 'Open weights', unit: '' },
  { id: 'measured', label: 'Most measured', unit: 'benchmarks' },
] as const;
type Breaker = (typeof BREAKERS)[number]['id'];

function evidence(s: Standing, by: Breaker | null): { order: number; text: string } {
  const speed = speedRows(s.model.slug)[0]?.tps.p50;
  const proof = coverage(s.model.slug);
  switch (by) {
    case null:
      return { order: 0, text: `${s.value.toFixed(1)} ${pm(s.ci)}` };
    case 'cheapest':
      return { order: s.blended, text: usd(s.blended) };
    case 'fastest':
      return speed === undefined ? { order: Infinity, text: 'Unverified' } : { order: -speed, text: `${speed} tok/s` };
    case 'open':
      return { order: s.model.weights === 'open' ? 0 : 1, text: s.model.weights === 'open' ? 'Open' : 'Closed' };
    case 'measured':
      return { order: -proof.verified, text: `${proof.verified} of ${proof.of}` };
  }
}

function TiePanel({ ctx }: { ctx: DossierCtx }) {
  const [by, setBy] = useState<Breaker | null>(null);
  if (!ctx.tied.length)
    return (
      <div className="border-t border-line px-3 py-3">
        <h3 className="text-[13px] font-semibold text-ink">No tie to break</h3>
        <p className="mt-0.5 text-[12.5px] leading-snug text-ink3">No listed model falls inside the tie band on this date.</p>
      </div>
    );
  const group = [ctx.me, ...ctx.tied].map((s) => ({ s, e: evidence(s, by) })).sort((a, b) => a.e.order - b.e.order);
  return (
    <div className="border-t border-line px-3 py-3">
      <h3 className="text-[13px] font-semibold text-ink">{group.length} models are tied, so you choose</h3>
      <p className="mt-0.5 text-[12.5px] leading-snug text-ink3">The evidence does not separate them. Pick a tie-breaker to sort the group. ModelSpec does not pick one for you.</p>
      <div role="radiogroup" aria-label="Tie-breaker" className="mt-2 flex flex-wrap gap-1">
        {BREAKERS.map((b) => (
          <button
            key={b.id}
            type="button"
            role="radio"
            aria-checked={by === b.id}
            onClick={() => setBy(by === b.id ? null : b.id)}
            className={`rounded-[4px] border px-2 py-0.5 text-[12px] ${by === b.id ? 'border-focus/60 bg-focus/12 text-ink' : 'border-line text-ink3 hover:text-ink'}`}
          >
            {b.label}
          </button>
        ))}
      </div>
      <ul className="mt-2 space-y-0.5">
        {group.map(({ s, e }) => {
          const l = look(ctx, s.model);
          return (
            <li key={s.model.slug} className="flex items-center gap-2 text-[12.5px]">
              <ModelGlyph shape={l.shape} color={l.color} ring={l.role === 'focus'} size={13} />
              <span className="text-ink2">{s.model.short}</span>
              <span className={`num ml-auto text-[11.5px] ${e.text === 'Unverified' ? 'text-[#fda4b2]' : 'text-ink'}`}>{e.text}</span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

export function Rail({ ctx, custom, onPin, onReset }: { ctx: DossierCtx; custom: boolean; onPin: (slug: string) => void; onReset: () => void }) {
  const scroller = useRef<HTMLOListElement>(null);
  // Keep the focus model in view inside the list. The page itself must not scroll.
  useEffect(() => {
    const box = scroller.current;
    const row = box?.querySelector<HTMLElement>('[data-focus]');
    if (box && row) box.scrollTop = Math.max(0, row.offsetTop - box.offsetTop - box.clientHeight / 2);
  }, [ctx.focus.slug, ctx.epoch]);
  return (
    <aside aria-label="Listed models" className="relative min-w-0 border-t border-line bg-card/40 min-[73.75rem]:min-h-[600px] min-[73.75rem]:border-l min-[73.75rem]:border-t-0">
      {/* Out of the flow on wide screens, so the plot sets the height and the list scrolls. */}
      <div className="flex flex-col min-[73.75rem]:absolute min-[73.75rem]:inset-0">
      <div className="flex items-start justify-between gap-2 px-3 pb-2 pt-3">
        <div>
          <h3 className="text-[13px] font-semibold text-ink">{ctx.listed.length} listed models</h3>
          <p className="text-[12.5px] leading-snug text-ink3">
            {ctx.rivals.length ? `Comparing with ${list(ctx.rivals.map((r) => r.model.short))}.` : 'Click a model to compare.'} {ctx.rivals.length ? 'Click to change.' : ''}
          </p>
        </div>
        {custom && (
          <button type="button" onClick={onReset} className="inline-flex shrink-0 items-center gap-1 rounded-[4px] px-1.5 py-0.5 text-[12px] text-ink3 hover:bg-raised hover:text-ink">
            <Icon name="reset" size={12} />
            Reset
          </button>
        )}
      </div>
      <div className="grid grid-cols-[22px_16px_minmax(0,1fr)_auto_52px] gap-x-1.5 border-b border-line pb-1 pl-2.5 pr-3 text-[11px] text-ink3">
        <span />
        <span />
        <span>Model</span>
        <span>Composite</span>
        <span className="text-right">$/1M</span>
      </div>
      <ol ref={scroller} className="max-h-[372px] min-h-0 flex-1 overflow-y-auto py-1 [scrollbar-color:#2c3a51_transparent] [scrollbar-width:thin] min-[73.75rem]:max-h-none">
        {ctx.standings.map((s) => (
          <Row key={s.model.slug} ctx={ctx} s={s} onPin={onPin} />
        ))}
      </ol>
        <TiePanel ctx={ctx} />
      </div>
    </aside>
  );
}
