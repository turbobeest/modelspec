import { forwardRef, type ReactNode } from 'react';
import type { DossierCtx } from '../context';
import { shiftLine } from '../data/copy';
import { coverage } from '../data/extras';
import { DOSSIERS } from '../data/facts';
import { LABS, type SampleSlug } from '../data/models';
import type { EpochId } from '../data/types';
import { day, ordinal, pm, rankSpan, usd } from '../lib/format';
import { CopyText, Icon, Monogram, WeightsBadge } from './bits';
import { EpochSwitch, ReleaseRug } from './TimeMachine';

function Readout({ label, value, unit, note }: { label: string; value: string; unit?: string; note: ReactNode }) {
  return (
    <div className="min-w-0 border-line sm:border-l sm:pl-3 sm:first:border-l-0 sm:first:pl-0">
      <dt className="text-[12px] text-ink3">{label}</dt>
      <dd className="num flex h-7 items-baseline whitespace-nowrap text-[21px] font-semibold leading-7 text-ink">
        {value}
        {unit && <span className="ml-1.5 text-[12px] font-normal text-ink2">{unit}</span>}
      </dd>
      <dd className="whitespace-nowrap text-[11.5px] text-ink3">{note}</dd>
    </div>
  );
}

export const Identity = forwardRef<HTMLDivElement, { ctx: DossierCtx; onEpoch: (e: EpochId) => void }>(function Identity({ ctx, onEpoch }, timeMachine) {
  const { focus, me } = ctx;
  const proof = coverage(focus.slug);
  const { links } = DOSSIERS[focus.slug as SampleSlug];
  return (
    <section aria-label="Model" className="grid gap-x-10 gap-y-5 min-[67.5rem]:grid-cols-[minmax(0,1fr)_minmax(0,1.08fr)]">
      <div className="flex min-w-0 flex-col justify-between gap-5">
        <div className="flex gap-4">
          <Monogram text={LABS[focus.lab].mono} />
          <div className="min-w-0">
            <h1 className="text-[32px] font-semibold leading-[1.1] tracking-[-0.02em] text-ink sm:text-[38px]">{focus.name}</h1>
            <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px] text-ink2">
              <span className="flex items-center gap-1">
                <code className="num text-[12.5px] text-ink">{focus.id}</code>
                <CopyText text={focus.id} label="Copy the model ID" />
              </span>
              <span>Released {day(focus.released)}</span>
              <WeightsBadge model={focus} />
            </div>
            <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[13px]">
              {links.map((l) => (
                <a key={l.url} href={l.url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-[#8fd6f8] underline decoration-[#8fd6f8]/35 underline-offset-3 hover:decoration-[#8fd6f8]">
                  {l.label}
                  <Icon name="external" size={11} />
                </a>
              ))}
            </div>
          </div>
        </div>
        <dl className="grid grid-cols-2 gap-x-3 gap-y-4 xs:grid-cols-3 sm:grid-cols-5">
          <Readout label="Rank" value={String(me.rank)} unit={`of ${me.of}`} note={me.best === me.worst ? 'no ties' : `range ${rankSpan(me.best, me.worst)}`} />
          <Readout label="Composite" value={me.value.toFixed(1)} unit={pm(me.ci)} note="0 to 100 index" />
          <Readout label="Percentile" value={ordinal(me.percentile)} note={`of ${me.of} listed`} />
          <Readout label="Blended price" value={usd(me.blended)} note="per 1M, 10:1 blend" />
          <Readout label="Evidence" value={String(proof.verified)} unit={`of ${proof.of}`} note="benchmarks verified" />
        </dl>
      </div>
      <div ref={timeMachine} className="min-w-0 rounded-[9px] border border-line bg-card/60 p-3">
        <EpochSwitch ctx={ctx} onChange={onEpoch} />
        <div className="mt-2">
          <ReleaseRug ctx={ctx} />
        </div>
        <p className="mt-1 text-[12.5px] leading-snug text-ink2" aria-live="polite">
          {shiftLine(ctx)} <span className="text-ink3">Every plot uses this date.</span>
        </p>
      </div>
    </section>
  );
});
