import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { automaticPins, makeCtx } from './context';
import { SAMPLES, type SampleSlug } from './data/models';
import type { EpochId } from './data/types';
import { ExportModal } from './export/ExportModal';
import type { ExportKind } from './export/render';
import { Conversion, Footer, Method } from './page/Closing';
import { Directory } from './page/Directory';
import { applicable, Explorer, type View } from './page/Explorer';
import { Facts } from './page/Facts';
import { Identity } from './page/Identity';
import { togglePin, type PinState } from './page/Rail';
import { Synopsis } from './page/Synopsis';
import { EpochSwitch } from './page/TimeMachine';
import { TopBar } from './page/TopBar';
import type { TabId } from './plot/def';
import { plotById } from './plots';

const onRouteChange = (fn: () => void) => {
  window.addEventListener('hashchange', fn);
  window.addEventListener('popstate', fn);
  return () => {
    window.removeEventListener('hashchange', fn);
    window.removeEventListener('popstate', fn);
  };
};

function currentRouteKey(): string {
  const hash = location.hash.slice(1).trim();
  if (hash) return hash;
  const path = location.pathname.replace(/\/+$/, '');
  if (path === '/m' || path === '/m/index.html') return 'directory';
  const match = path.match(/^\/m\/(?:[^/]+\/)?([^/]+)$/);
  if (match) return match[1];
  return '';
}

function useRoute(): SampleSlug | 'directory' {
  const name = useSyncExternalStore(onRouteChange, currentRouteKey);
  if (name === 'directory') return name;
  return SAMPLES.find((s) => s === name) ?? SAMPLES[0];
}

export function App() {
  const route = useRoute();
  const inDirectory = route === 'directory';
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [inDirectory]);
  return inDirectory ? (
    <>
      <TopBar slug={null} plotLabel="" onExport={() => {}} />
      <main className="mx-auto max-w-[1440px] space-y-10 px-4 py-6 md:px-6">
        <Directory />
        <Conversion />
        <Footer />
      </main>
    </>
  ) : (
    <Dossier key={route} slug={route} />
  );
}

// Kept outside the page component, so a switch to another model keeps the date and the open plot.
const remembered: { epoch: EpochId; plot: string; perTab: Partial<Record<TabId, string>>; variants: Record<string, string>; view: View } = {
  epoch: 'today',
  plot: 'pareto',
  perTab: {},
  variants: {},
  view: 'plot',
};

function Dossier({ slug }: { slug: SampleSlug }) {
  const [epoch, setEpoch] = useState(remembered.epoch);
  const [plotId, setPlotId] = useState(remembered.plot);
  const [variants, setVariants] = useState(remembered.variants);
  const [view, setView] = useState(remembered.view);
  const [pinned, setPinned] = useState<PinState | null>(null);
  const [exporting, setExporting] = useState<ExportKind | null>(null);
  const timeMachine = useRef<HTMLDivElement>(null);
  const [docked, setDocked] = useState(false);

  const ctx = useMemo(() => makeCtx(slug, epoch, pinned?.pins ?? null), [slug, epoch, pinned]);
  const wanted = plotById(plotId);
  const plot = wanted.notApplicable?.(ctx) ? applicable(ctx, wanted.tab)[0] : wanted;
  const variant = variants[plot.id] ?? plot.variants?.[0].id ?? '';

  useEffect(() => {
    Object.assign(remembered, { epoch, plot: plotId, variants, view });
    remembered.perTab[plotById(plotId).tab] = plotId;
  }, [epoch, plotId, variants, view]);

  useEffect(() => {
    const observer = new IntersectionObserver(([e]) => setDocked(!e.isIntersecting && e.boundingClientRect.top < 0), { rootMargin: '-60px 0px 0px 0px' });
    observer.observe(timeMachine.current!);
    return () => observer.disconnect();
  }, []);

  const onPin = useCallback((s: string) => setPinned((was) => (s === slug ? was : togglePin(was ?? { pins: automaticPins(ctx.focus, epoch), age: [0, 1, 2] }, s))), [slug, ctx.focus, epoch]);

  return (
    <>
      <TopBar slug={slug} plotLabel={plot.label} onExport={setExporting} />
      <div
        inert={!docked}
        className={`fixed inset-x-0 top-13 z-30 border-b border-line bg-page/95 backdrop-blur-sm transition-[transform,opacity] duration-200 motion-reduce:transition-none ${docked ? '' : '-translate-y-full opacity-0'}`}
      >
        <div className="mx-auto flex max-w-[1440px] items-center gap-4 px-4 py-1.5 md:px-6">
          <span className="hidden whitespace-nowrap text-[13px] font-semibold text-ink sm:block">{ctx.focus.name}</span>
          <span className="num hidden whitespace-nowrap text-[12px] text-ink3 min-[56.25rem]:block">
            {ctx.asOf}, {ctx.listed.length} models
          </span>
          <div className="w-full sm:ml-auto sm:w-[440px]">
            <EpochSwitch ctx={ctx} onChange={setEpoch} compact />
          </div>
        </div>
      </div>
      <main className="mx-auto max-w-[1440px] space-y-4 px-4 py-4 md:px-6">
        <Identity ref={timeMachine} ctx={ctx} onEpoch={setEpoch} />
        <Synopsis ctx={ctx} />
        <Explorer
          ctx={ctx}
          plot={plot}
          variant={variant}
          view={view}
          customPins={!!pinned}
          onTab={(t: TabId) => setPlotId(applicable(ctx, t).find((p) => p.id === remembered.perTab[t])?.id ?? applicable(ctx, t)[0].id)}
          onPlot={setPlotId}
          onVariant={(id) => setVariants((v) => ({ ...v, [plot.id]: id }))}
          onView={setView}
          onPin={onPin}
          onResetPins={() => setPinned(null)}
          onExport={() => setExporting('plot')}
        />
        <div className="space-y-12 pt-7">
          <Facts ctx={ctx} />
          <Method />
          <Conversion />
          <Footer />
        </div>
      </main>
      {exporting && <ExportModal kind={exporting} ctx={ctx} plot={plot} variant={variant} onKind={setExporting} onClose={() => setExporting(null)} />}
    </>
  );
}
