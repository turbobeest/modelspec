import { COMPOSITE_BENCHES } from '../data/benchmarks';
import { liveModels } from '../data/models';
import { BUTTON, KeyButton, Wordmark } from './bits';
import { DIRECTORY_HASH, METHOD_URL } from './links';

/** How the numbers are made. Due-diligence readers look for this before they trust a rank. */
export function Method() {
  return (
    <section aria-label="How the numbers are made" className="grid gap-x-10 gap-y-4 text-[13.5px] leading-[1.55] text-ink2 md:grid-cols-3">
      <div>
        <h2 className="font-semibold text-ink">How the composite &amp; price blend work</h2>
        <p className="mt-1">
          The composite is the unweighted plain average of six category indices (reasoning, coding, math, knowledge, instruction following and multilingual) across {COMPOSITE_BENCHES.length} primary benchmarks. Blended price uses a 10:1 input:output token ratio matching <code className="num text-[12.5px]">/v1/decide</code> (<code className="num text-[12.5px]">DEFAULT_TASK_TOKENS</code>). Price is never part of the composite.
        </p>
      </div>
      <div>
        <h2 className="font-semibold text-ink">What a tie means</h2>
        <p className="mt-1">Two models are tied when the gap between them is inside its own 95% interval. ModelSpec then says that the evidence does not separate them, and you choose with a tie-breaker.</p>
      </div>
      <div>
        <h2 className="font-semibold text-ink">Adaptive landscape view</h2>
        <p className="mt-1">Every plot is re-computed from the live ModelSpec catalogue. Switch between At Launch and Today (Live) to see how a model&apos;s standing shifts as newer releases enter the listings.</p>
      </div>
    </section>
  );
}

export function Conversion() {
  return (
    <section aria-label="Get programmatic access" className="relative overflow-hidden rounded-[10px] border border-line2 bg-card">
      <div className="grid items-center gap-x-12 gap-y-6 p-6 sm:p-8 min-[56.25rem]:grid-cols-[minmax(0,1fr)_auto]">
        <div>
          <p className="max-w-[64ch] text-[20px] font-medium leading-[1.4] tracking-[-0.005em] text-ink">
            Dossiers and adaptive plots are live and free for humans. Need workload-matched Analysis of Alternatives (<code className="num text-[17px] text-[#8fd6f8]">/v1/decide</code>), tie-breaker evidence, or programmatic API &amp; MCP access?
          </p>
        </div>
        <div className="flex flex-wrap gap-2.5">
          <KeyButton className="h-11 px-5 text-[15px]" />
          <a href={DIRECTORY_HASH} className={`${BUTTON.secondary} h-11 px-4 text-[14px]`}>
            Browse Dossier Directory
          </a>
        </div>
      </div>
      {/* The base line of the mark, so the strip closes the page on the same axis the plots stand on. */}
      <div aria-hidden className="h-[3px] bg-[#3fb68b]" />
    </section>
  );
}

export function Footer() {
  return (
    <footer className="flex flex-wrap items-center justify-between gap-x-8 gap-y-3 border-t border-line py-6 text-[12.5px] text-ink3">
      <Wordmark size={22} />
      <p className="max-w-[78ch]">
        ModelSpec is an evidence-based model evaluation and Analysis of Alternatives platform listing {liveModels().length} models with live adaptive plots.{' '}
        <a href={METHOD_URL} target="_blank" rel="noreferrer" className="text-ink2 underline underline-offset-3 hover:text-ink">
          Read the method
        </a>
      </p>
    </footer>
  );
}
