import { useEffect, useRef, useState } from 'react';
import type { DossierCtx } from '../context';
import { COHORTS } from '../data/rank';
import type { CohortId } from '../data/types';
import type { PlotDef } from '../plot/def';
import { LivePlot } from '../plot/LivePlot';
import { BUTTON, Icon } from './bits';

export interface PlotLightboxProps {
  ctx: DossierCtx;
  plot: PlotDef;
  variant: string;
  cohort: CohortId;
  onCohort: (cohort: CohortId) => void;
  onVariant: (variant: string) => void;
  onPin: (slug: string) => void;
  onExport: () => void;
  onClose: () => void;
}

export function PlotLightbox({
  ctx,
  plot,
  variant,
  cohort,
  onCohort,
  onVariant,
  onPin,
  onExport,
  onClose,
}: PlotLightboxProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const [isFullscreen, setIsFullscreen] = useState(false);

  useEffect(() => {
    const dialogEl = dialogRef.current;
    const fsEl = contentRef.current;
    if (!dialogEl) return;
    if (!dialogEl.open) dialogEl.showModal();
    const onFsChange = () => setIsFullscreen(document.fullscreenElement === fsEl);
    document.addEventListener('fullscreenchange', onFsChange);
    return () => {
      document.removeEventListener('fullscreenchange', onFsChange);
      if (fsEl && document.fullscreenElement === fsEl) {
        void document.exitFullscreen().catch(() => {});
      }
      if (dialogEl.open) dialogEl.close();
    };
  }, []);

  const toggleFullscreen = async () => {
    const fsEl = contentRef.current;
    if (!fsEl) return;
    try {
      if (document.fullscreenElement === fsEl) {
        await document.exitFullscreen();
      } else if (typeof fsEl.requestFullscreen === 'function') {
        await fsEl.requestFullscreen();
      }
    } catch {
      // Fullscreen may be unavailable or denied in embedded contexts.
    }
  };

  const handleExport = async () => {
    const fsEl = contentRef.current;
    if (fsEl && document.fullscreenElement === fsEl) {
      try {
        await document.exitFullscreen();
      } catch {
        // Ignore if fullscreen already exited.
      }
    }
    onClose();
    onExport();
  };

  return (
    <dialog
      ref={dialogRef}
      onClose={onClose}
      onClick={(e) => {
        if (e.target === dialogRef.current) onClose();
      }}
      aria-label={`${plot.label} pop-out`}
      className={
        isFullscreen
          ? 'm-0 h-screen w-screen max-h-none max-w-none bg-plot text-ink backdrop:bg-black/80'
          : 'm-auto max-h-[92vh] w-[min(94vw,1520px)] max-w-none overflow-hidden rounded-[12px] border border-line2 bg-plot text-ink shadow-[0_24px_80px_rgb(0_0_0/0.75)] backdrop:bg-black/75'
      }
    >
      <div
        ref={contentRef}
        className={isFullscreen ? 'flex h-screen w-screen flex-col bg-plot text-ink' : 'flex h-full max-h-[inherit] flex-col bg-plot text-ink'}
      >
        <header className="flex flex-wrap items-center gap-3 border-b border-line bg-card px-4 py-2.5 sm:px-5">
          <div className="min-w-0">
            <h2 className="truncate text-[15px] font-semibold text-ink">{plot.label}</h2>
            <p className="num text-[11.5px] text-ink3">
              {ctx.focus.name} · {ctx.listed.length} models shown · {ctx.asOf}
            </p>
          </div>
          <div className="ml-auto flex flex-wrap items-center gap-2">
            <div role="radiogroup" aria-label="Plot cohort" className="flex rounded-[5px] border border-line bg-plot p-0.5">
              {COHORTS.map((c) => (
                <button
                  key={c.id}
                  type="button"
                  role="radio"
                  aria-checked={c.id === cohort}
                  onClick={() => onCohort(c.id)}
                  className={`whitespace-nowrap rounded-[3px] px-2 py-0.5 text-[12px] ${c.id === cohort ? 'bg-[#1b2942] text-ink' : 'text-ink3 hover:text-ink'}`}
                >
                  {c.label}
                </button>
              ))}
            </div>
            {plot.variants && (
              <div role="radiogroup" aria-label="Plot version" className="flex rounded-[5px] border border-line bg-plot p-0.5">
                {plot.variants.map((v) => (
                  <button
                    key={v.id}
                    type="button"
                    role="radio"
                    aria-checked={v.id === variant}
                    onClick={() => onVariant(v.id)}
                    className={`whitespace-nowrap rounded-[3px] px-2 py-0.5 text-[12px] ${v.id === variant ? 'bg-[#1b2942] text-ink' : 'text-ink3 hover:text-ink'}`}
                  >
                    {v.label}
                  </button>
                ))}
              </div>
            )}
            <button type="button" onClick={() => void handleExport()} className={`${BUTTON.secondary} h-7.5 text-[12.5px]`}>
              <Icon name="download" size={13} />
              Export
            </button>
            <button
              type="button"
              onClick={() => void toggleFullscreen()}
              className={`${BUTTON.secondary} h-7.5 text-[12.5px]`}
              aria-pressed={isFullscreen}
            >
              <svg width={13} height={13} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth={1.6} aria-hidden>
                {isFullscreen ? (
                  <path d="M6 2v4H2M10 2v4h4M6 14v-4H2M10 14v-4h4" />
                ) : (
                  <path d="M2 6V2h4M14 6V2h-4M2 10v4h4M14 10v4h-4" />
                )}
              </svg>
              {isFullscreen ? 'Exit fullscreen' : 'Fullscreen'}
            </button>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close pop-out"
              className={`${BUTTON.quiet} h-7.5 px-2.5 text-[13px]`}
            >
              ✕
            </button>
          </div>
        </header>
        <div className="flex-1 overflow-auto p-3 sm:p-5">
          <LivePlot key={`${plot.id}-${cohort}-${isFullscreen ? 'fs' : 'modal'}`} def={plot} ctx={ctx} variant={variant} onPick={onPin} />
        </div>
      </div>
    </dialog>
  );
}
