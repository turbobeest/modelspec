import { useState, type ReactNode } from 'react';
import type { Shape } from '../context';
import type { Model } from '../data/types';
import { Glyph, LogoMark, MonogramMark } from '../plot/prims';
import { C } from '../plot/theme';
import { KEY_URL } from './links';

const ICONS = {
  external: 'M6.5 3.5H3.5v9h9v-3M9 3h4v4M13 3 7.5 8.5',
  chevron: 'm4 6 4 4 4-4',
  copy: 'M5.5 5.5v-3h8v8h-3M2.5 5.5h8v8h-8z',
  check: 'm3 8.5 3.2 3.2L13 5',
  download: 'M8 2.5v7.5M4.8 7 8 10.2 11.2 7M3 13.5h10',
  close: 'm4 4 8 8M12 4l-8 8',
  table: 'M2.5 3h11v10h-11zM2.5 6.3h11M2.5 9.6h11M6.5 3v10',
  search: 'M7 11.5a4.5 4.5 0 1 0 0-9 4.5 4.5 0 0 0 0 9ZM10.3 10.3 13.5 13.5',
  image: 'M2.5 3h11v10h-11zM2.5 11l3.2-3.2 2.4 2.4 2-2 3.4 3.3',
  reset: 'M3 8a5 5 0 1 0 1.6-3.7M3 2.8v3h3',
} as const;

export function Icon({ name, size = 14, className = '' }: { name: keyof typeof ICONS; size?: number; className?: string }) {
  return (
    <svg viewBox="0 0 16 16" width={size} height={size} fill="none" stroke="currentColor" strokeWidth={1.4} strokeLinecap="round" strokeLinejoin="round" aria-hidden className={`shrink-0 ${className}`}>
      <path d={ICONS[name]} />
    </svg>
  );
}

export function Wordmark({ size = 26, compact = false }: { size?: number; compact?: boolean }) {
  return (
    <span className="flex items-center gap-2">
      <svg width={size} height={size} viewBox="0 0 40 40" aria-hidden>
        <LogoMark x={0} y={0} size={40} tile />
      </svg>
      <span className={`text-[17px] font-semibold tracking-[-0.01em] text-ink ${compact ? 'max-[23.5rem]:hidden' : ''}`}>
        Model<span className="font-normal">Spec</span>
      </span>
    </span>
  );
}

const BASE = 'inline-flex items-center justify-center gap-1.5 whitespace-nowrap rounded-[5px] font-medium transition-colors';
export const BUTTON = {
  primary: `${BASE} bg-ink px-3.5 font-semibold text-[#06121c] hover:bg-white`,
  secondary: `${BASE} border border-line2 bg-raised px-3 text-ink hover:border-ink3`,
  quiet: `${BASE} px-2 text-ink2 hover:bg-raised hover:text-ink`,
} as const;

export function KeyButton({ className = 'h-8.5 text-[13px]' }: { className?: string }) {
  return (
    <a href={KEY_URL} target="_blank" rel="noreferrer" className={`${BUTTON.primary} ${className}`}>
      Grab an API key
    </a>
  );
}

export function WeightsBadge({ model }: { model: Model }) {
  const open = model.weights === 'open';
  return (
    <span className={`inline-flex items-center gap-1.5 rounded-[4px] border px-1.5 py-px text-[12px] font-medium ${open ? 'border-good/50 bg-good/10 text-[#6ee7b7]' : 'border-line2 bg-raised text-ink2'}`}>
      <svg viewBox="0 0 12 12" width={10} height={10} fill="none" stroke="currentColor" strokeWidth={1.4} aria-hidden>
        <rect x={2} y={5.5} width={8} height={5} rx={1} />
        <path d={open ? 'M4 5.5V3.6a2 2 0 0 1 3.8-.8' : 'M4 5.5V3.6a2 2 0 0 1 4 0v1.9'} />
      </svg>
      {open ? 'Open weights' : 'Closed weights'}
    </span>
  );
}

export function CopyText({ text, label }: { text: string; label: string }) {
  const [state, setState] = useState<'idle' | 'done' | 'blocked'>('idle');
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setState('done');
    } catch {
      setState('blocked');
    }
    setTimeout(() => setState('idle'), 1800);
  };
  return (
    <button type="button" onClick={copy} aria-label={label} title={label} className="inline-flex items-center gap-1 rounded-[3px] p-0.5 text-ink3 hover:text-ink">
      <Icon name={state === 'done' ? 'check' : 'copy'} size={13} className={state === 'done' ? 'text-good' : ''} />
      <span aria-live="polite" className="text-[11px]">
        {state === 'done' ? 'Copied' : state === 'blocked' ? 'Clipboard blocked, select the text' : ''}
      </span>
    </button>
  );
}

export function ModelGlyph({ shape, color, ring = false, hollow = false, size = 14 }: { shape: Shape; color: string; ring?: boolean; hollow?: boolean; size?: number }) {
  return (
    <svg width={size} height={size} viewBox="-8 -8 16 16" aria-hidden className="shrink-0">
      {ring && <circle r={6.8} fill="none" stroke={C.focus} strokeWidth={1.3} />}
      <Glyph shape={shape} r={ring ? 3.8 : 4.6} fill={hollow ? 'none' : color} stroke={hollow ? color : 'none'} sw={hollow ? 1.3 : 0} dash={hollow ? '2 1.6' : undefined} />
    </svg>
  );
}

export function Monogram({ text, size = 56 }: { text: string; size?: number }) {
  return (
    <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} aria-hidden className="shrink-0">
      <MonogramMark text={text} size={size} />
    </svg>
  );
}

export function Section({ id, title, aside, children }: { id: string; title: string; aside?: ReactNode; children: ReactNode }) {
  return (
    <section aria-labelledby={id}>
      <div className="mb-4 flex flex-wrap items-baseline justify-between gap-x-6 gap-y-1">
        <h2 id={id} className="text-[21px] font-semibold tracking-[-0.01em] text-ink">
          {title}
        </h2>
        {aside && <div className="max-w-[68ch] text-[13px] text-ink3">{aside}</div>}
      </div>
      {children}
    </section>
  );
}
