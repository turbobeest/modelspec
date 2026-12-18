interface HostDownloads {
  save(file: { filename: string; data: Blob }): Promise<unknown>;
}

declare global {
  interface Window {
    claude?: { use(name: string): Promise<HostDownloads | null> };
  }
}

// Inside a Claude artifact the page cannot start a download itself, so it asks the host.
let host: Promise<HostDownloads | null> | undefined;
export const prepareDownloads = () => (host ??= window.claude?.use ? window.claude.use('downloads').catch(() => null) : Promise.resolve(null));

const REASONS: Record<string, string> = {
  declined: 'The download was declined.',
  rate_limited: 'Too many downloads in a short time. Wait a moment and try again.',
};

/** Saves the file and returns the line to show. */
export async function save(filename: string, data: Blob): Promise<{ ok: boolean; text: string }> {
  const downloads = await prepareDownloads();
  if (downloads) {
    try {
      await downloads.save({ filename, data });
      return { ok: true, text: `Saved ${filename}` };
    } catch (e) {
      const code = (e as { code?: string }).code ?? '';
      return { ok: false, text: REASONS[code] ?? 'This viewer cannot save files. Right-click the preview and choose Save image.' };
    }
  }
  if (window.claude) return { ok: false, text: 'This viewer cannot save files. Right-click the preview and choose Save image.' };
  const url = URL.createObjectURL(data);
  const a = Object.assign(document.createElement('a'), { href: url, download: filename });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30_000);
  return { ok: true, text: `Saved ${filename}` };
}
