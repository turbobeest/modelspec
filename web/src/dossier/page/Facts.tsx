import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { DossierCtx } from '../context';
import { DOSSIERS, FACT_STATES, type Cell, type Dossier, type FactState, type Offering } from '../data/facts';
import type { SampleSlug } from '../data/models';
import { clamp } from '../plot/scale';
import { day } from '../lib/format';
import { Icon, Section } from './bits';

interface Opened {
  cell: Cell;
  label: string;
  anchor: HTMLElement;
}

const STATE_TEXT: Record<FactState, string> = {
  verified: 'text-ink',
  unverified: 'text-[#fda4b2]',
  not_disclosed: 'text-[#fda4b2]',
  requires_contract: 'text-[#fbc775]',
  not_offered: 'text-ink3',
};

const keyReadings = (c: Cell): [string, string] =>
  c.state === 'unverified' ? ['Has a reading, not shown', 'Has not confirmed it'] : c.state === 'not_disclosed' ? ['No statement found', 'No statement found'] : [c.value, c.value];

/** The source number. Every cell has one, and it opens the record behind the value. */
function Cite({ cell, label, open, onOpen }: { cell: Cell; label: string; open: boolean; onOpen: (o: Opened) => void }) {
  return (
    <button
      type="button"
      aria-haspopup="dialog"
      aria-expanded={open}
      aria-label={`Source ${cell.source} for ${label}`}
      onClick={(e) => onOpen({ cell, label, anchor: e.currentTarget })}
      className={`num inline-flex h-[17px] min-w-[17px] shrink-0 items-center justify-center rounded-[3px] border px-1 text-[10.5px] leading-none transition-colors ${
        open ? 'border-focus bg-focus text-[#06121c]' : cell.state === 'verified' ? 'border-good/45 bg-good/10 text-[#6ee7b7] hover:border-good' : 'border-line2 bg-raised text-ink2 hover:border-ink3'
      }`}
    >
      {cell.source}
    </button>
  );
}

function Provenance({ opened, dossier, host, onClose }: { opened: Opened; dossier: Dossier; host: HTMLElement; onClose: () => void }) {
  const ref = useRef<HTMLDivElement>(null);
  const [at, setAt] = useState<{ left: number; top: number } | null>(null);
  const { cell, label, anchor } = opened;
  const source = dossier.sources.find((s) => s.n === cell.source)!;
  const [first, second] = keyReadings(cell);

  useLayoutEffect(() => {
    const a = anchor.getBoundingClientRect();
    const h = host.getBoundingClientRect();
    const box = ref.current!.getBoundingClientRect();
    const below = a.bottom + 8 + box.height <= window.innerHeight || a.top - 8 - box.height < 60;
    setAt({
      left: clamp(a.left - h.left + a.width / 2 - box.width / 2, 0, Math.max(0, h.width - box.width)),
      top: below ? a.bottom - h.top + 8 : a.top - h.top - 8 - box.height,
    });
    ref.current!.focus({ preventScroll: true });
  }, [anchor, host]);

  useEffect(() => {
    const away = (e: PointerEvent) => {
      const t = e.target as Node;
      if (!ref.current?.contains(t) && !anchor.contains(t)) onClose();
    };
    const esc = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      onClose();
      anchor.focus();
    };
    document.addEventListener('pointerdown', away);
    document.addEventListener('keydown', esc);
    return () => {
      document.removeEventListener('pointerdown', away);
      document.removeEventListener('keydown', esc);
    };
  }, [anchor, onClose]);

  return (
    <div
      ref={ref}
      role="dialog"
      aria-label={`Provenance of ${label}`}
      tabIndex={-1}
      className="absolute z-30 w-[min(344px,100%)] rounded-[8px] border border-line2 bg-[#0d1422] p-3.5 text-[12.5px] shadow-[0_18px_48px_rgb(0_0_0/0.6)] outline-none"
      style={at ?? { left: 0, top: 0, visibility: 'hidden' }}
    >
      <div className="flex items-start justify-between gap-3">
        <div>
          <p className="text-ink3">{label}</p>
          <p className={`num text-[15px] font-semibold ${STATE_TEXT[cell.state]}`}>{cell.value}</p>
        </div>
        <button type="button" onClick={onClose} aria-label="Close" className="rounded-[3px] p-0.5 text-ink3 hover:text-ink">
          <Icon name="close" size={14} />
        </button>
      </div>
      <a href={source.url} target="_blank" rel="noreferrer" className="mt-2 block rounded-[5px] border border-line bg-raised px-2.5 py-1.5 hover:border-ink3">
        <span className="flex items-center gap-1 font-medium text-ink">
          {source.title}
          <Icon name="external" size={11} />
        </span>
        <span className="block truncate text-[11.5px] text-[#8fd6f8]">{source.url.replace('https://', '')}</span>
      </a>
      <dl className="mt-2.5 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-ink2">
        <dt className="text-ink3">Read at</dt>
        <dd>{cell.region}</dd>
        <dt className="text-ink3">First key</dt>
        <dd className="num text-[11.5px] leading-5">{first}</dd>
        <dt className="text-ink3">Second key</dt>
        <dd className="num text-[11.5px] leading-5">{second}</dd>
        <dt className="text-ink3">Last checked</dt>
        <dd className="num text-[11.5px] leading-5">{day(cell.checked)}</dd>
      </dl>
      <p className="mt-2.5 border-t border-line pt-2 leading-snug text-ink2">
        <span className={`font-medium ${STATE_TEXT[cell.state]}`}>{FACT_STATES[cell.state].label}.</span> {FACT_STATES[cell.state].meaning}
      </p>
      <p className="mt-1.5 leading-snug text-ink3">Method: two blind readers from different model families read the region, and code compares their answers. This is a sample record, so nobody has checked this value.</p>
    </div>
  );
}

const COLUMNS: { id: Exclude<keyof Offering, 'provider' | 'region'>; label: string; unit?: string }[] = [
  { id: 'input', label: 'Input', unit: '$/1M' },
  { id: 'cached', label: 'Cached input', unit: '$/1M' },
  { id: 'output', label: 'Output', unit: '$/1M' },
  { id: 'batch', label: 'Batch', unit: 'in / out' },
  { id: 'tiers', label: 'Prompt-length tiers', unit: 'in / out' },
  { id: 'eu', label: 'EU residency', unit: 'eu_resident' },
  { id: 'retention', label: 'Retention' },
  { id: 'zeroRetention', label: 'Zero retention' },
];

export function Facts({ ctx }: { ctx: DossierCtx }) {
  const dossier = DOSSIERS[ctx.focus.slug as SampleSlug];
  const [opened, setOpened] = useState<Opened | null>(null);
  const [host, setHost] = useState<HTMLElement | null>(null);
  const close = useCallback(() => setOpened(null), []);
  const open = (o: Opened) => setOpened((was) => (was?.cell === o.cell ? null : o));
  const cells = [...dossier.specs, ...dossier.offerings.flatMap((o) => COLUMNS.map((c) => o[c.id]))];
  const states = (Object.keys(FACT_STATES) as FactState[]).map((s) => ({ s, n: cells.filter((c) => c.state === s).length })).filter((x) => x.n);

  return (
    <Section id="facts" title="Two-Key Machine-Verified Facts" aside="Two blind readers from different model families read each source. A value appears only when they agree. Click a number to see its record.">
      <div ref={setHost} className="relative">
        <div className="grid grid-cols-1 gap-px overflow-hidden rounded-t-[9px] border border-line bg-line xs:grid-cols-2 min-[62.5rem]:grid-cols-4">
          {dossier.specs.map((f) => (
            <div key={f.id} className={`bg-card p-4 ${f.wide ? 'xs:col-span-2' : ''}`}>
              <div className="flex items-center justify-between gap-2">
                <h3 className="text-[12.5px] text-ink3">{f.label}</h3>
                <Cite cell={f} label={f.label} open={opened?.cell === f} onOpen={open} />
              </div>
              <p className={`mt-1 text-[18px] font-semibold leading-6 ${/^[\d$]/.test(f.value) ? 'num text-[17px]' : ''} ${STATE_TEXT[f.state]}`}>{f.value}</p>
              {f.detail && <p className="mt-0.5 text-[12.5px] leading-snug text-ink2">{f.detail}</p>}
            </div>
          ))}
        </div>
        <div className="scrollx rounded-b-[9px] border border-t-0 border-line bg-card">
          <table className="w-full min-w-[1010px] border-collapse text-[12.5px]">
            <caption className="px-4 pb-1 pt-3.5 text-left text-[13px] font-semibold text-ink">
              {dossier.offerings.length} offerings, with input and output prices per 1M tokens
            </caption>
            <thead>
              <tr className="border-b border-line text-left align-bottom">
                <th scope="col" className="px-4 py-2 font-medium text-ink2">
                  Provider
                </th>
                {COLUMNS.map((c) => (
                  <th key={c.id} scope="col" className="px-3 py-2 font-medium text-ink2">
                    {c.label}
                    {c.unit && <span className={`block text-[11px] font-normal text-ink3 ${c.unit === 'eu_resident' ? 'num' : ''}`}>{c.unit}</span>}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {dossier.offerings.map((o) => (
                <tr key={`${o.provider}${o.region}`} className="border-b border-line/70 last:border-0 hover:bg-raised/50">
                  <th scope="row" className="whitespace-nowrap px-4 py-2 text-left font-medium text-ink">
                    {o.provider}
                    <span className="num block text-[11px] font-normal text-ink3">{o.region}</span>
                  </th>
                  {COLUMNS.map((c) => (
                    <td key={c.id} className="px-3 py-2">
                      <span className="flex items-center gap-1.5 whitespace-nowrap">
                        <span className={`${/^[\d$]|^(True|False)$|^Over/.test(o[c.id].value) ? 'num text-[12px]' : ''} ${STATE_TEXT[o[c.id].state]}`}>{o[c.id].value}</span>
                        <Cite cell={o[c.id]} label={`${c.label}, ${o.provider} (${o.region})`} open={opened?.cell === o[c.id]} onOpen={open} />
                      </span>
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="mt-3 flex flex-wrap items-start justify-between gap-x-8 gap-y-3 text-[12.5px]">
          <ul className="flex flex-wrap gap-x-4 gap-y-1">
            {states.map(({ s, n }) => (
              <li key={s} title={FACT_STATES[s].meaning} className={STATE_TEXT[s]}>
                <span className="num text-[12px]">{n}</span> <span className="text-ink2">{FACT_STATES[s].label.toLowerCase()}</span>
              </li>
            ))}
          </ul>
          <ol className="flex max-w-[92ch] flex-wrap gap-x-4 gap-y-1">
            {dossier.sources.map((s) => (
              <li key={s.n}>
                <a href={s.url} target="_blank" rel="noreferrer" className="text-ink3 underline decoration-line2 underline-offset-3 hover:text-ink">
                  <span className="num text-[11px] no-underline">{s.n}</span> {s.title}
                </a>
              </li>
            ))}
          </ol>
        </div>
        {opened && host && <Provenance key={`${opened.label}`} opened={opened} dossier={dossier} host={host} onClose={close} />}
      </div>
    </Section>
  );
}
