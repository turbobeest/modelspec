import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { automaticPins, makeCtx } from './context';
import { fetchLiveDossierBundle, LIVE, resolveLiveModel, dossierPathFor } from './data/liveStore';
import type { CohortId, EpochId } from './data/types';
import type { ExportKind } from './export/render';
import { Conversion, Footer, Method } from './page/Closing';
import { Directory } from './page/Directory';
import { applicable, Explorer, type View } from './page/Explorer';
import { Facts } from './page/Facts';
import { Identity } from './page/Identity';
import { PlotLightbox } from './page/PlotLightbox';
import { togglePin, type PinState } from './page/Rail';
import { Synopsis } from './page/Synopsis';
import { EpochSwitch } from './page/TimeMachine';
import { TopBar } from './page/TopBar';
import type { TabId } from './plot/def';
import { plotById } from './plots';

const ExportModal = lazy(() => import('./export/ExportModal').then((m) => ({ default: m.ExportModal })));

const onRouteChange = (fn: () => void) => {
  window.addEventListener('hashchange', fn);
  window.addEventListener('popstate', fn);
  return () => {
    window.removeEventListener('hashchange', fn);
    window.removeEventListener('popstate', fn);
  };
};

function currentRouteKey(): string {
  const path = location.pathname.replace(/\/+$/, '');
  const match = path.match(/^\/m\/(.+)$/);
  if (match && match[1] !== 'index.html') return match[1];
  const hash = location.hash.slice(1).trim();
  if (hash === 'directory' || hash.includes('/')) return hash;
  return 'directory';
}

function useRouteKey(): string {
  return useSyncExternalStore(onRouteChange, currentRouteKey, () => 'directory');
}

function setDocumentMeta(title: string, canonical: string | null, noindex: boolean) {
  document.title = title;
  let link = document.querySelector<HTMLLinkElement>('link[rel="canonical"]');
  if (canonical) {
    if (!link) {
      link = document.createElement('link');
      link.rel = 'canonical';
      document.head.appendChild(link);
    }
    link.href = canonical;
  } else if (link) {
    link.remove();
  }

  let robots = document.querySelector<HTMLMetaElement>('meta[name="robots"]');
  if (noindex) {
    if (!robots) {
      robots = document.createElement('meta');
      robots.name = 'robots';
      document.head.appendChild(robots);
    }
    robots.content = 'noindex, follow';
  } else if (robots) {
    robots.remove();
  }
}

export function App() {
  const routeKey = useRouteKey();
  const [status, setStatus] = useState<'loading' | 'ready' | 'error'>(LIVE.hydrated ? 'ready' : 'loading');
  const [errorMsg, setErrorMsg] = useState<string>('');
  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    if (LIVE.hydrated && reloadTick === 0) return;
    let active = true;
    fetchLiveDossierBundle()
      .then(() => {
        if (active) setStatus('ready');
      })
      .catch((err: unknown) => {
        if (!active) return;
        setErrorMsg(err instanceof Error ? err.message : 'Failed to load dossier data.');
        setStatus('error');
      });
    return () => {
      active = false;
    };
  }, [reloadTick]);

  const inDirectory = routeKey === 'directory' || routeKey === '';
  const resolved = status === 'ready' && !inDirectory ? resolveLiveModel(routeKey) : null;

  useEffect(() => {
    window.scrollTo(0, 0);
  }, [routeKey]);

  useEffect(() => {
    if (status !== 'ready') return;
    if (inDirectory) {
      setDocumentMeta('Model Dossiers · ModelSpec', 'https://modelspec.dev/m/', false);
    } else if (resolved) {
      setDocumentMeta(
        `${resolved.name} Dossier · ModelSpec`,
        `https://modelspec.dev${dossierPathFor(resolved)}`,
        false,
      );
    } else {
      setDocumentMeta('Model Not Found · ModelSpec', null, true);
    }
  }, [status, inDirectory, resolved]);

  if (status === 'loading') {
    return (
      <>
        <TopBar slug={null} plotLabel="" onExport={() => {}} />
        <main className="mx-auto max-w-[1440px] px-4 py-16 md:px-6">
          <div className="rounded-[9px] border border-line bg-card p-8 text-center">
            <p className="text-[15px] font-medium text-ink">Loading live ModelSpec dossier data…</p>
            <p className="mt-1 text-[13px] text-ink3">Fetching verified specs, offerings, and benchmark records.</p>
          </div>
        </main>
      </>
    );
  }

  if (status === 'error') {
    return (
      <>
        <TopBar slug={null} plotLabel="" onExport={() => {}} />
        <main className="mx-auto max-w-[1440px] px-4 py-16 md:px-6">
          <div className="rounded-[9px] border border-line2 bg-card p-8 text-center">
            <h1 className="text-[20px] font-semibold text-ink">Could not load live dossier data</h1>
            <p className="mt-2 text-[14px] text-ink2">{errorMsg}</p>
            <button
              type="button"
              onClick={() => {
                setStatus('loading');
                setReloadTick((n) => n + 1);
              }}
              className="mt-4 inline-flex h-9 items-center rounded-[6px] border border-line2 bg-plot px-4 text-[13px] font-medium text-ink hover:border-focus"
            >
              Retry
            </button>
          </div>
        </main>
      </>
    );
  }

  if (inDirectory) {
    return (
      <>
        <TopBar slug={null} plotLabel="" onExport={() => {}} />
        <main className="mx-auto max-w-[1440px] space-y-10 px-4 py-6 md:px-6">
          <Directory />
          <Conversion />
          <Footer />
        </main>
      </>
    );
  }

  if (!resolved) {
    return (
      <>
        <TopBar slug={null} plotLabel="" onExport={() => {}} />
        <main className="mx-auto max-w-[1440px] space-y-8 px-4 py-12 md:px-6">
          <section className="rounded-[9px] border border-line2 bg-card p-8">
            <h1 className="text-[24px] font-semibold text-ink">Model dossier not found</h1>
            <p className="mt-2 max-w-[64ch] text-[14px] text-ink2">
              No listed model matches <code className="num text-ink">{routeKey}</code> in the current live ModelSpec catalogue.
            </p>
            <a
              href="/m/"
              className="mt-5 inline-flex h-9 items-center rounded-[6px] border border-line2 bg-plot px-4 text-[13px] font-medium text-[#8fd6f8] hover:border-focus"
            >
              Browse Dossier Directory
            </a>
          </section>
          <Conversion />
          <Footer />
        </main>
      </>
    );
  }

  return <Dossier key={resolved.id} slug={resolved.slug} />;
}

const remembered: { epoch: EpochId; cohort: CohortId; plot: string; perTab: Partial<Record<TabId, string>>; variants: Record<string, string>; view: View } = {
  epoch: 'today',
  cohort: 'frontier',
  plot: 'pareto',
  perTab: {},
  variants: {},
  view: 'plot',
};

function Dossier({ slug }: { slug: string }) {
  const [epoch, setEpoch] = useState(remembered.epoch);
  const [cohort, setCohort] = useState(remembered.cohort);
  const [plotId, setPlotId] = useState(remembered.plot);
  const [variants, setVariants] = useState(remembered.variants);
  const [view, setView] = useState(remembered.view);
  const [pinned, setPinned] = useState<PinState | null>(null);
  const [poppedOut, setPoppedOut] = useState(false);
  const [exporting, setExporting] = useState<ExportKind | null>(null);
  const timeMachine = useRef<HTMLDivElement>(null);
  const [docked, setDocked] = useState(false);

  const ctx = useMemo(() => makeCtx(slug, epoch, pinned?.pins ?? null, cohort), [slug, epoch, pinned, cohort]);
  const wanted = plotById(plotId);
  const plot = wanted.notApplicable?.(ctx) ? applicable(ctx, wanted.tab)[0] : wanted;
  const variant = variants[plot.id] ?? plot.variants?.[0].id ?? '';

  useEffect(() => {
    Object.assign(remembered, { epoch, cohort, plot: plotId, variants, view });
    remembered.perTab[plotById(plotId).tab] = plotId;
  }, [epoch, cohort, plotId, variants, view]);

  useEffect(() => {
    if (!timeMachine.current) return;
    const observer = new IntersectionObserver(([e]) => setDocked(!e.isIntersecting && e.boundingClientRect.top < 0), { rootMargin: '-60px 0px 0px 0px' });
    observer.observe(timeMachine.current);
    return () => observer.disconnect();
  }, []);

  const onPin = useCallback((s: string) => setPinned((was) => (s === slug ? was : togglePin(was ?? { pins: automaticPins(ctx.focus, epoch, cohort), age: [0, 1, 2] }, s))), [slug, ctx.focus, epoch, cohort]);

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
          cohort={cohort}
          customPins={!!pinned}
          onTab={(t: TabId) => setPlotId(applicable(ctx, t).find((p) => p.id === remembered.perTab[t])?.id ?? applicable(ctx, t)[0].id)}
          onPlot={setPlotId}
          onVariant={(id) => setVariants((v) => ({ ...v, [plot.id]: id }))}
          onView={setView}
          onCohort={setCohort}
          onPin={onPin}
          onResetPins={() => setPinned(null)}
          onPopout={() => setPoppedOut(true)}
          onExport={() => {
            setPoppedOut(false);
            setExporting('plot');
          }}
        />
        <div className="space-y-12 pt-7">
          <Facts ctx={ctx} />
          <Method />
          <Conversion />
          <Footer />
        </div>
      </main>
      {poppedOut && (
        <PlotLightbox
          ctx={ctx}
          plot={plot}
          variant={variant}
          cohort={cohort}
          onCohort={setCohort}
          onVariant={(id) => setVariants((v) => ({ ...v, [plot.id]: id }))}
          onPin={onPin}
          onExport={() => {
            setPoppedOut(false);
            setExporting('plot');
          }}
          onClose={() => setPoppedOut(false)}
        />
      )}
      {exporting && (
        <Suspense fallback={null}>
          <ExportModal kind={exporting} ctx={ctx} plot={plot} variant={variant} onKind={setExporting} onClose={() => setExporting(null)} />
        </Suspense>
      )}
    </>
  );
}
