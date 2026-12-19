import { useRef, type KeyboardEvent } from 'react';
import type { DossierCtx } from '../context';
import { bench } from '../data/benchmarks';
import { COHORTS } from '../data/rank';
import type { CohortId } from '../data/types';
import { list } from '../lib/format';
import type { PlotDef, TabId } from '../plot/def';
import { LivePlot } from '../plot/LivePlot';
import { PLOTS, TABS } from '../plots';
import { BUTTON, Icon } from './bits';
import { Rail } from './Rail';

export const applicable = (ctx: DossierCtx, tab: TabId) => PLOTS.filter((p) => p.tab === tab && !p.notApplicable?.(ctx));

export type View = 'plot' | 'table';

function Segmented<T extends string>({ label, value, options, onChange }: { label: string; value: T; options: { id: T; label: string }[]; onChange: (id: T) => void }) {
  return (
    <div role="radiogroup" aria-label={label} className="flex rounded-[5px] border border-line bg-plot p-0.5">
      {options.map((o) => (
        <button
          key={o.id}
          type="button"
          role="radio"
          aria-checked={o.id === value}
          onClick={() => onChange(o.id)}
          className={`whitespace-nowrap rounded-[3px] px-2 py-0.5 text-[12px] ${o.id === value ? 'bg-[#1b2942] text-ink' : 'text-ink3 hover:text-ink'}`}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

function DataTable({ def, ctx, variant }: { def: PlotDef; ctx: DossierCtx; variant: string }) {
  const { head, rows } = def.table(ctx, variant);
  const gaps = def.gaps?.(ctx, variant);
  return (
    <div className="px-4 py-4 sm:px-5">
      <h3 className="text-[17px] font-semibold text-ink">{def.title(ctx, variant)}</h3>
      <p className="mt-0.5 text-[12.5px] text-ink3">The numbers behind the plot. {gaps}</p>
      <div className="scrollx mt-3 max-h-[560px] overflow-y-auto rounded-[6px] border border-line">
        <table className="w-full border-collapse text-[12.5px]">
          <thead>
            <tr>
              {head.map((h, i) => (
                <th key={`${h}${i}`} scope="col" className="sticky top-0 whitespace-nowrap border-b border-line bg-raised px-3 py-1.5 text-left font-medium text-ink2">
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={i} className="border-b border-line/60 last:border-0 hover:bg-raised/60">
                {r.map((c, j) => (
                  <td key={j} className={`whitespace-nowrap px-3 py-1 ${/^[-+−±$\d]/.test(c) ? 'num text-[11.5px] text-ink' : /^(Unverified|Not )/.test(c) ? 'text-[#fda4b2]' : 'text-ink2'}`}>
                    {c}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-3 text-[12px] leading-relaxed text-ink3">Sources: {list(def.credits(ctx, variant).map((id) => `${bench(id).name} (${bench(id).verified ?? 'unverified'})`))}. Re-plotted by ModelSpec.</p>
    </div>
  );
}

export interface ExplorerProps {
  ctx: DossierCtx;
  plot: PlotDef;
  variant: string;
  view: View;
  cohort: CohortId;
  customPins: boolean;
  onTab: (tab: TabId) => void;
  onPlot: (id: string) => void;
  onVariant: (id: string) => void;
  onView: (view: View) => void;
  onCohort: (cohort: CohortId) => void;
  onPin: (slug: string) => void;
  onResetPins: () => void;
  onPopout: () => void;
  onExport: () => void;
}

export function Explorer({ ctx, plot, variant, view, cohort, customPins, onTab, onPlot, onVariant, onView, onCohort, onPin, onResetPins, onPopout, onExport }: ExplorerProps) {
  const tabs = useRef<HTMLDivElement>(null);
  const tab = TABS.find((t) => t.id === plot.tab)!;
  const plots = applicable(ctx, tab.id);
  const hidden = PLOTS.filter((p) => p.tab === tab.id && p.notApplicable?.(ctx));
  const onKey = (e: KeyboardEvent) => {
    const step = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
    if (!step) return;
    e.preventDefault();
    const next = (TABS.indexOf(tab) + step + TABS.length) % TABS.length;
    onTab(TABS[next].id);
    tabs.current?.querySelectorAll('button')[next].focus();
  };
  return (
    <section aria-label="Plots" id="plots" className="overflow-hidden rounded-[10px] border border-line2 bg-plot">
      <div ref={tabs} role="tablist" aria-label="Plot groups" onKeyDown={onKey} className="scrollx flex border-b border-line bg-card">
        {TABS.map((t) => {
          const on = t.id === tab.id;
          return (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={on}
              aria-controls="plot-panel"
              tabIndex={on ? 0 : -1}
              onClick={() => onTab(t.id)}
              className={`relative flex-1 whitespace-nowrap px-4 py-2.5 text-[13.5px] font-medium transition-colors ${on ? 'bg-plot text-ink' : 'text-ink3 hover:bg-raised hover:text-ink'}`}
            >
              {t.label}
              {on && <span aria-hidden className="absolute inset-x-0 top-0 h-[2px] bg-focus" />}
            </button>
          );
        })}
      </div>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b border-line px-3 py-2 sm:px-4">
        <div role="group" aria-label={`Plots in ${tab.label}`} className="flex flex-wrap gap-1">
          {plots.map((p) => (
            <button
              key={p.id}
              type="button"
              aria-pressed={p.id === plot.id}
              onClick={() => onPlot(p.id)}
              className={`whitespace-nowrap rounded-[5px] border px-2.5 py-1 text-[12.5px] transition-colors ${p.id === plot.id ? 'border-focus/55 bg-focus/12 font-medium text-ink' : 'border-transparent text-ink2 hover:bg-raised hover:text-ink'}`}
            >
              {p.label}
            </button>
          ))}
        </div>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <Segmented label="Model cohort" value={cohort} options={COHORTS} onChange={onCohort} />
          {plot.variants && <Segmented label="Version of this plot" value={variant} options={plot.variants} onChange={onVariant} />}
          <Segmented label="View" value={view} options={[{ id: 'plot', label: 'Plot' }, { id: 'table', label: 'Data' }]} onChange={onView} />
          <button type="button" onClick={onPopout} className={`${BUTTON.secondary} h-7 text-[12.5px]`}>
            <svg width={13} height={13} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth={1.6} aria-hidden>
              <path d="M9.5 2.5h4v4M13.5 2.5l-5 5M6.5 13.5h-4v-4M2.5 13.5l5-5" />
            </svg>
            Pop out
          </button>
          <button type="button" onClick={onExport} className={`${BUTTON.secondary} h-7 text-[12.5px]`}>
            <Icon name="download" size={13} />
            Export plot
          </button>
        </div>
      </div>
      <div className="grid min-[73.75rem]:grid-cols-[minmax(0,1fr)_318px]">
        <div id="plot-panel" role="tabpanel" aria-label={plot.label} className="min-w-0">
          {view === 'plot' ? <LivePlot key={plot.id} def={plot} ctx={ctx} variant={variant} onPick={onPin} /> : <DataTable def={plot} ctx={ctx} variant={variant} />}
          {hidden.map((p) => (
            <p key={p.id} className="border-t border-line px-4 py-2.5 text-[12.5px] text-ink3 sm:px-5">
              <span className="font-medium text-ink2">{p.label} is not shown.</span> {p.notApplicable!(ctx)}
            </p>
          ))}
        </div>
        <Rail ctx={ctx} custom={customPins} onPin={onPin} onReset={onResetPins} />
      </div>
    </section>
  );
}
