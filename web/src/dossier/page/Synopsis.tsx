import type { DossierCtx } from '../context';
import { EDITORIAL, standingLine, SYNOPSIS } from '../data/copy';
import type { SampleSlug } from '../data/models';
import { day } from '../lib/format';

export function Synopsis({ ctx }: { ctx: DossierCtx }) {
  const slug = ctx.focus.slug as SampleSlug;
  const note = EDITORIAL[slug];
  return (
    <div className="grid gap-4 min-[62.5rem]:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)]">
      <section aria-labelledby="synopsis" className="rounded-[9px] border border-line bg-card px-5 py-4">
        <h2 id="synopsis" className="text-[13px] font-medium text-ink3">
          What it is great at, and the catch
        </h2>
        <div className="mt-1.5 max-w-[72ch] space-y-1.5 text-[16px] leading-[1.5] text-ink" aria-live="polite">
          {SYNOPSIS[slug](ctx).map((s) => (
            <p key={s}>{s}</p>
          ))}
        </div>
        <p className="mt-2.5 flex max-w-[96ch] gap-2.5 text-[13.5px] leading-[1.5] text-ink2">
          <svg width={16} height={16} viewBox="0 0 16 16" aria-hidden className="mt-0.5 shrink-0">
            <circle cx={5.8} cy={8} r={4.4} fill="none" stroke="#38BDF8" strokeWidth={1.4} />
            <circle cx={10.2} cy={8} r={4.4} fill="none" stroke="#38BDF8" strokeWidth={1.4} />
          </svg>
          {standingLine(ctx)}
        </p>
      </section>
      <aside aria-labelledby="editorial" className="rounded-[9px] border border-human/35 bg-[#17130d] px-5 py-4">
        <p className="inline-block rounded-[4px] border border-human/45 px-2 py-0.5 text-[11.5px] font-medium text-[#fbc775]">Editorial Note · Signed &amp; Dated · Separate from Verified Facts</p>
        <h2 id="editorial" className="mt-2 text-[16px] font-semibold leading-snug text-[#fdf1dc]">
          {note.headline}
        </h2>
        <p className="mt-1 max-w-[70ch] text-[13.5px] leading-[1.5] text-[#dccfb8]">{note.body}</p>
        <p className="mt-1 max-w-[70ch] text-[13.5px] font-medium leading-[1.5] text-[#f3e4c8]">{note.advice}</p>
        <p className="mt-2 flex flex-wrap justify-between gap-x-4 text-[12.5px] text-[#b9a888]">
          <span>
            ModelSpec Editorial Desk, <time dateTime={note.date}>{day(note.date)}</time>
          </span>
          <span>Sample text, no real session behind it</span>
        </p>
      </aside>
    </div>
  );
}
