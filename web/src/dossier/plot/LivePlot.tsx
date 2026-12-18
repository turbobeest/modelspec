import { useCallback, useLayoutEffect, useRef, useState } from 'react';
import type { DossierCtx } from '../context';
import type { PlotDef } from './def';
import { PlotFrame } from './Frame';
import type { TipAt } from './ui';

export function useWidth<T extends HTMLElement>(): [React.RefObject<T | null>, number] {
  const ref = useRef<T>(null);
  const [width, setWidth] = useState(0);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const read = () => setWidth(Math.floor(el.getBoundingClientRect().width));
    read();
    const observer = new ResizeObserver(read);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  return [ref, width];
}

const TONES = { good: 'text-good', bad: 'text-[#fda4b2]', focus: 'text-focus', muted: 'text-ink3' } as const;

function Tooltip({ tip, width }: { tip: TipAt; width: number }) {
  const box = 252;
  const right = tip.x + 18 + box <= width;
  const left = right ? tip.x + 18 : Math.max(4, tip.x - 18 - box);
  return (
    <div
      role="status"
      className="pointer-events-none absolute z-20 rounded-md border border-line2 bg-[#0d1422]/97 px-3 py-2.5 text-[12px] leading-snug shadow-[0_10px_28px_rgb(0_0_0/0.5)]"
      style={{ left, top: Math.max(4, tip.y - 22), width: box }}
    >
      <div className="font-semibold text-ink">{tip.data.title}</div>
      {tip.data.sub && <div className="text-ink3">{tip.data.sub}</div>}
      {tip.data.rows.length > 0 && (
        <dl className="mt-1.5 grid grid-cols-[1fr_auto] gap-x-3 gap-y-0.5">
          {tip.data.rows.map((r) => (
            <div key={r.k} className="contents">
              <dt className="text-ink3">{r.k}</dt>
              <dd className={`num text-right text-[11.5px] ${r.tone ? TONES[r.tone] : 'text-ink'}`}>{r.v}</dd>
            </div>
          ))}
        </dl>
      )}
      {tip.data.note && <div className="mt-1.5 border-t border-line pt-1.5 text-ink2">{tip.data.note}</div>}
    </div>
  );
}

export function LivePlot({ def, ctx, variant, onPick }: { def: PlotDef; ctx: DossierCtx; variant: string; onPick: (slug: string) => void }) {
  const [ref, width] = useWidth<HTMLDivElement>();
  const [tip, setTip] = useState<TipAt | null>(null);
  const showTip = useCallback((t: TipAt | null) => setTip(t), []);
  const w = Math.max(width, def.minWidth ?? 320);
  return (
    <div ref={ref} className="scrollx">
      {width > 0 && (
        <div className="live relative" style={{ width: w }} data-plot={def.id}>
          <PlotFrame def={def} ctx={ctx} variant={variant} width={w} live showTip={showTip} onPick={onPick} />
          {tip && <Tooltip tip={tip} width={w} />}
        </div>
      )}
    </div>
  );
}
