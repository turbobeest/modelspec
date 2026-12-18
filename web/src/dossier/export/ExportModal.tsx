import { useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import type { DossierCtx } from '../context';
import { BUTTON, Icon } from '../page/bits';
import type { PlotDef } from '../plot/def';
import { draw, SIZES, toPng, type ExportKind, type Picture } from './render';
import { prepareDownloads, save } from './save';

type Format = 'png' | 'svg';

interface Ready {
  picture: Picture;
  blob: Blob;
  url: string;
  format: Format;
  scale: number;
}

const fileSize = (bytes: number) => (bytes >= 1e6 ? `${(bytes / 1e6).toFixed(1)} MB` : `${Math.round(bytes / 1e3)} KB`);

function Choice<T extends string | number>({ label, value, options, onChange, note }: { label: string; value: T; options: { id: T; label: string }[]; onChange: (id: T) => void; note?: ReactNode }) {
  return (
    <fieldset>
      <legend className="mb-1.5 text-[12.5px] text-ink3">{label}</legend>
      <div className="flex flex-wrap gap-1.5">
        {options.map((o) => (
          <label
            key={o.id}
            className={`cursor-pointer rounded-[5px] border px-2.5 py-1 text-[12.5px] has-focus-visible:outline-2 has-focus-visible:outline-offset-2 has-focus-visible:outline-focus ${o.id === value ? 'border-focus/60 bg-focus/12 text-ink' : 'border-line2 text-ink2 hover:border-ink3'}`}
          >
            <input type="radio" name={label} checked={o.id === value} onChange={() => onChange(o.id)} className="sr-only" />
            {o.label}
          </label>
        ))}
      </div>
      {note && <p className="mt-1.5 text-[12px] leading-snug text-ink3">{note}</p>}
    </fieldset>
  );
}

export function ExportModal({ kind, ctx, plot, variant, onKind, onClose }: { kind: ExportKind; ctx: DossierCtx; plot: PlotDef; variant: string; onKind: (k: ExportKind) => void; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [sizeId, setSizeId] = useState('wide');
  const [format, setFormat] = useState<Format>('png');
  const [scale, setScale] = useState(2);
  const [ready, setReady] = useState<Ready | null>(null);
  const [status, setStatus] = useState<{ ok: boolean; text: string } | null>(null);
  const size = useMemo(() => SIZES[kind].find((s) => s.id === sizeId) ?? SIZES[kind][0], [kind, sizeId]);

  useEffect(() => {
    dialog.current?.showModal();
    void prepareDownloads();
  }, []);

  // The preview is the finished file itself, so what you see is what you save.
  useEffect(() => {
    let current = true;
    let url = '';
    const run = async () => {
      await Promise.resolve();
      if (!current) return;
      setStatus(null);
      const picture = draw(kind, size, ctx, plot, variant);
      const blob = format === 'svg' ? picture.svg : await toPng(picture, scale);
      if (!current) return;
      url = URL.createObjectURL(blob);
      setReady({ picture, blob, url, format, scale });
    };
    run().catch((e: Error) => current && setStatus({ ok: false, text: `The image could not be drawn. ${e.message}` }));
    return () => {
      current = false;
      if (url) setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
  }, [kind, size, format, scale, ctx, plot, variant]);

  const fresh = ready && ready.format === format && ready.scale === scale;
  const filename = ready ? `${ready.picture.name}.${format}` : '';
  const pixels = ready ? (format === 'svg' ? `${ready.picture.width} × ${ready.picture.height}` : `${ready.picture.width * scale} × ${ready.picture.height * scale}`) : '';

  const copy = async () => {
    if (!ready) return;
    try {
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': toPng(ready.picture, scale) })]);
      setStatus({ ok: true, text: 'Copied the PNG. Paste it into a post or a message.' });
    } catch {
      setStatus({ ok: false, text: 'This viewer blocks the clipboard. Download the file instead.' });
    }
  };

  return (
    <dialog
      ref={dialog}
      aria-labelledby="export-title"
      onClose={onClose}
      onClick={(e) => e.target === dialog.current && dialog.current.close()}
      className="m-auto max-h-[calc(100dvh-24px)] w-[min(1240px,calc(100vw-24px))] max-w-none overflow-auto rounded-[12px] border border-line2 bg-card p-0 text-ink shadow-[0_40px_120px_rgb(0_0_0/0.7)]"
    >
      <div className="flex items-center justify-between border-b border-line px-5 py-3">
        <h2 id="export-title" className="text-[16px] font-semibold">
          Export preview
        </h2>
        <button type="button" onClick={() => dialog.current?.close()} aria-label="Close the export preview" className="rounded-[4px] p-1 text-ink3 hover:bg-raised hover:text-ink">
          <Icon name="close" size={16} />
        </button>
      </div>
      <div className="grid min-[58.75rem]:grid-cols-[minmax(0,1fr)_292px]">
        <div className="flex min-h-[220px] items-center justify-center bg-page p-4 sm:p-6">
          {ready ? (
            <img
              src={ready.url}
              data-export={kind}
              alt={kind === 'summary' ? `Summary card for ${ctx.focus.name}` : `${plot.label} for ${ctx.focus.name}`}
              width={ready.picture.width}
              height={ready.picture.height}
              className="h-auto max-h-[70dvh] w-auto max-w-full rounded-[4px] shadow-[0_0_0_1px_#2c3a51,0_20px_60px_rgb(0_0_0/0.5)]"
            />
          ) : (
            <p className="text-ink3">Drawing the image</p>
          )}
        </div>
        <div className="flex flex-col gap-4 border-t border-line p-5 min-[58.75rem]:border-l min-[58.75rem]:border-t-0">
          <Choice
            label="What to export"
            value={kind}
            options={[
              { id: 'summary', label: 'Summary card' },
              { id: 'plot', label: 'Active plot' },
            ]}
            onChange={onKind}
            note={kind === 'summary' ? `The pitch, top specs and credits around the active plot, ${plot.label}.` : `${plot.label}, with the watermark and credits baked in.`}
          />
          <Choice label="Size" value={size.id} options={SIZES[kind].map((s) => ({ id: s.id, label: s.label }))} onChange={setSizeId} />
          <Choice
            label="Format"
            value={format}
            options={[
              { id: 'png', label: 'PNG' },
              { id: 'svg', label: 'SVG' },
            ]}
            onChange={setFormat}
            note={format === 'svg' ? 'The SVG carries its own fonts, so it looks the same everywhere.' : undefined}
          />
          {format === 'png' && (
            <Choice
              label="Resolution"
              value={scale}
              options={[
                { id: 1, label: '1x' },
                { id: 2, label: '2x' },
                { id: 3, label: '3x' },
              ]}
              onChange={setScale}
            />
          )}
          <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 border-t border-line pt-3 text-[12px]">
            <dt className="text-ink3">File</dt>
            <dd className="num break-words text-[11px] leading-[18px] text-ink2">{filename}</dd>
            <dt className="text-ink3">Pixels</dt>
            <dd className="num text-[11px] leading-[18px] text-ink2">{pixels}</dd>
            <dt className="text-ink3">Size</dt>
            <dd className="num text-[11px] leading-[18px] text-ink2">{ready && fresh ? fileSize(ready.blob.size) : 'Drawing'}</dd>
          </dl>
          <div className="mt-auto flex flex-wrap gap-2">
            <button type="button" disabled={!fresh} onClick={async () => ready && setStatus(await save(filename, ready.blob))} className={`${BUTTON.primary} h-10 flex-1 text-[14px] disabled:opacity-50`}>
              <Icon name="download" size={15} />
              Download {format.toUpperCase()}
            </button>
            <button type="button" disabled={!ready} onClick={copy} className={`${BUTTON.secondary} h-10 text-[13.5px]`}>
              Copy PNG
            </button>
          </div>
          <p aria-live="polite" className={`min-h-[18px] text-[12.5px] leading-snug ${status?.ok ? 'text-[#6ee7b7]' : 'text-[#fda4b2]'}`}>
            {status?.text}
          </p>
        </div>
      </div>
    </dialog>
  );
}
