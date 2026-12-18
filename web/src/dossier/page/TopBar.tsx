import { useEffect, useRef, useState } from 'react';
import { dossierPathFor } from '../data/liveStore';
import { featuredSlugs, LABS, maybeModel, type SampleSlug } from '../data/models';
import type { ExportKind } from '../export/render';
import { BUTTON, Icon, KeyButton, Wordmark } from './bits';
import { DIRECTORY_HASH, HOME_URL } from './links';

function Switcher({ slug }: { slug: SampleSlug | null }) {
  const featured = featuredSlugs(3);
  if (!featured.length) return null;
  return (
    <nav aria-label="Featured models" className="scrollx flex rounded-[6px] border border-line bg-plot p-[3px]">
      {featured.map((s) => {
        const m = maybeModel(s);
        if (!m) return null;
        return (
          <a
            key={s}
            href={dossierPathFor(m)}
            aria-current={s === slug ? 'page' : undefined}
            className={`whitespace-nowrap rounded-[4px] px-2.5 py-1 text-[12.5px] font-medium transition-colors ${s === slug ? 'bg-[#1b2942] text-ink' : 'text-ink3 hover:text-ink'}`}
          >
            {m.name}
          </a>
        );
      })}
    </nav>
  );
}

function Breadcrumb({ slug, className }: { slug: SampleSlug | null; className: string }) {
  const m = slug ? maybeModel(slug) : undefined;
  return (
    <nav aria-label="Breadcrumb" className={`items-center gap-2 whitespace-nowrap text-[13px] text-ink3 ${className}`}>
      <a href={DIRECTORY_HASH} className="hover:text-ink">
        Dossier Directory
      </a>
      {m && (
        <>
          <span aria-hidden>/</span>
          <a href={DIRECTORY_HASH} className="hover:text-ink">
            {LABS[m.lab].name}
          </a>
          <span aria-hidden>/</span>
          <span aria-current="page" className="text-ink2">
            {m.name}
          </span>
        </>
      )}
    </nav>
  );
}

function ExportMenu({ plotLabel, onExport }: { plotLabel: string; onExport: (kind: ExportKind) => void }) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: PointerEvent) => !box.current?.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false);
    document.addEventListener('pointerdown', away);
    document.addEventListener('keydown', esc);
    return () => {
      document.removeEventListener('pointerdown', away);
      document.removeEventListener('keydown', esc);
    };
  }, [open]);
  const item = (kind: ExportKind, title: string, text: string) => (
    <button
      type="button"
      role="menuitem"
      onClick={() => {
        setOpen(false);
        onExport(kind);
      }}
      className="block w-full rounded-[4px] px-3 py-2 text-left hover:bg-[#1b2942]"
    >
      <span className="block text-[13px] font-medium text-ink">{title}</span>
      <span className="block text-[12px] text-ink3">{text}</span>
    </button>
  );
  return (
    <div ref={box} className="relative">
      <button type="button" aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen((v) => !v)} className={`${BUTTON.secondary} h-8.5 text-[13px]`}>
        Export
        <Icon name="chevron" size={12} />
      </button>
      {open && (
        <div role="menu" className="absolute right-0 top-[calc(100%+6px)] z-50 w-72 rounded-[7px] border border-line2 bg-card p-1 shadow-[0_16px_40px_rgb(0_0_0/0.55)]">
          {item('summary', 'Summary Card', 'Pitch, plot, top specs and credits in one image')}
          {item('plot', 'Active Plot', `${plotLabel}, as PNG or SVG`)}
        </div>
      )}
    </div>
  );
}

export function TopBar({ slug, plotLabel, onExport }: { slug: SampleSlug | null; plotLabel: string; onExport: (kind: ExportKind) => void }) {
  return (
    <>
      <header className="sticky top-0 z-40 border-b border-line bg-page/95 backdrop-blur-sm">
        <div className="mx-auto flex h-13 max-w-[1440px] items-center gap-3 px-4 md:gap-4 md:px-6">
          <a href={HOME_URL} target="_blank" rel="noreferrer" aria-label="ModelSpec home">
            <Wordmark compact />
          </a>
          <Breadcrumb slug={slug} className="hidden border-l border-line pl-4 min-[83.75rem]:flex" />
          <div className="ml-auto hidden min-w-0 min-[56.25rem]:block">
            <Switcher slug={slug} />
          </div>
          <a href={DIRECTORY_HASH} className={`${BUTTON.quiet} h-8.5 text-[13px] max-[70rem]:hidden`}>
            Dossier Directory
          </a>
          <div className="ml-auto flex items-center gap-2 min-[56.25rem]:ml-0">
            {slug && <ExportMenu plotLabel={plotLabel} onExport={onExport} />}
            <KeyButton />
          </div>
        </div>
      </header>
      <div className="mx-auto flex max-w-[1440px] flex-col gap-2 px-4 pt-3 min-[83.75rem]:hidden md:px-6">
        <Breadcrumb slug={slug} className="flex" />
        <div className="min-[56.25rem]:hidden">
          <Switcher slug={slug} />
        </div>
      </div>
    </>
  );
}
