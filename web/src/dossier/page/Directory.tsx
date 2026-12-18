import { useMemo, useState } from 'react';
import { dossierPathFor } from '../data/liveStore';
import { LABS, liveModels } from '../data/models';
import { standings } from '../data/rank';
import type { LabId } from '../data/types';
import { day, pm, rankSpan, usd } from '../lib/format';
import { Icon, WeightsBadge } from './bits';

export function Directory() {
  const [query, setQuery] = useState('');
  const [lab, setLab] = useState<LabId | 'all'>('all');
  const [openOnly, setOpenOnly] = useState(false);
  const allModels = liveModels();
  const labIds = useMemo(() => [...new Set(allModels.map((m) => m.lab))].sort(), [allModels]);
  const table = useMemo(() => standings(allModels), [allModels]);
  const q = query.trim().toLowerCase();
  const rows = table.filter(
    (s) =>
      (lab === 'all' || s.model.lab === lab) &&
      (!openOnly || s.model.weights === 'open') &&
      (!q || `${s.model.name} ${s.model.id} ${LABS[s.model.lab].name}`.toLowerCase().includes(q)),
  );
  return (
    <div>
      <h1 className="text-[32px] font-semibold leading-tight tracking-[-0.02em] text-ink">Dossier Directory</h1>
      <p className="mt-1 max-w-[70ch] text-[14px] text-ink2">
        {allModels.length} listed models, ordered by composite. Models with overlapping intervals are not separated by the evidence. Every listed model links directly to its live dossier.
      </p>
      <div className="mt-5 flex flex-wrap items-center gap-2.5 text-[13px]">
        <label className="flex h-9 items-center gap-2 rounded-[6px] border border-line2 bg-plot px-2.5 text-ink3 focus-within:border-focus">
          <Icon name="search" />
          <span className="sr-only">Search models</span>
          <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Name or ID" className="w-44 bg-transparent text-ink outline-none placeholder:text-ink3" />
        </label>
        <select aria-label="Lab" value={lab} onChange={(e) => setLab(e.target.value as LabId | 'all')} className="h-9 rounded-[6px] border border-line2 bg-plot px-2.5 text-ink">
          <option value="all">All labs</option>
          {labIds.map((l) => (
            <option key={l} value={l}>
              {LABS[l].name}
            </option>
          ))}
        </select>
        <label className="flex h-9 cursor-pointer items-center gap-2 px-1 text-ink2">
          <input type="checkbox" checked={openOnly} onChange={(e) => setOpenOnly(e.target.checked)} className="accent-[#38bdf8]" />
          Open weights only
        </label>
        <span className="num ml-auto text-[12px] text-ink3">
          {rows.length} of {allModels.length}
        </span>
      </div>
      <div className="scrollx mt-3 rounded-[9px] border border-line bg-card">
        <table className="w-full min-w-[880px] border-collapse text-[13px]">
          <thead>
            <tr className="border-b border-line text-left text-[12.5px] text-ink3">
              {['Rank', 'Model', 'Lab', 'Released', 'Weights', 'Composite', 'Rank range', 'Blended $/1M', 'Dossier'].map((h) => (
                <th key={h} scope="col" className="whitespace-nowrap px-3.5 py-2 font-medium">
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.slice(0, 200).map((s) => {
              const href = dossierPathFor(s.model);
              return (
                <tr key={s.model.id} className="border-b border-line/60 last:border-0 hover:bg-focus/6">
                  <td className="num px-3.5 py-1.5 text-[12px] text-ink2">{s.rank}</td>
                  <td className="px-3.5 py-1.5">
                    <a href={href} className="block font-medium text-ink hover:text-[#8fd6f8] hover:underline underline-offset-3">
                      {s.model.name}
                    </a>
                    <span className="num block text-[11px] text-ink3">{s.model.id}</span>
                  </td>
                  <td className="px-3.5 py-1.5 text-ink2">{LABS[s.model.lab].name}</td>
                  <td className="num whitespace-nowrap px-3.5 py-1.5 text-[12px] text-ink2">{day(s.model.released)}</td>
                  <td className="px-3.5 py-1.5">
                    <WeightsBadge model={s.model} />
                  </td>
                  <td className="num whitespace-nowrap px-3.5 py-1.5 text-[12px] text-ink">
                    {s.value > 0 ? (
                      <>
                        {s.value.toFixed(1)} <span className="text-ink3">{pm(s.ci)}</span>
                      </>
                    ) : (
                      <span className="text-ink3">—</span>
                    )}
                  </td>
                  <td className="num whitespace-nowrap px-3.5 py-1.5 text-[12px] text-ink2">{rankSpan(s.best, s.worst)}</td>
                  <td className="num px-3.5 py-1.5 text-[12px] text-ink2">{s.model.hasPrice ? usd(s.blended) : '—'}</td>
                  <td className="whitespace-nowrap px-3.5 py-1.5">
                    <a href={href} className="font-medium text-[#8fd6f8] underline underline-offset-3">
                      Open dossier
                    </a>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {!rows.length && (
          <p className="px-4 py-8 text-center text-ink2">
            No listed model matches.{' '}
            <button
              type="button"
              onClick={() => {
                setQuery('');
                setLab('all');
                setOpenOnly(false);
              }}
              className="text-[#8fd6f8] underline underline-offset-3"
            >
              Reset filters
            </button>
          </p>
        )}
      </div>
    </div>
  );
}
