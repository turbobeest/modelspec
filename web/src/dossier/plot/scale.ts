export interface Scale {
  (v: number): number;
  domain: [number, number];
  range: [number, number];
}

const build = (fn: (v: number) => number, domain: [number, number], range: [number, number]): Scale => Object.assign(fn, { domain, range });

export function linear(domain: [number, number], range: [number, number]): Scale {
  const k = (range[1] - range[0]) / (domain[1] - domain[0]);
  return build((v) => range[0] + (v - domain[0]) * k, domain, range);
}

export function log(domain: [number, number], range: [number, number]): Scale {
  const a = Math.log10(domain[0]);
  const k = (range[1] - range[0]) / (Math.log10(domain[1]) - a);
  return build((v) => range[0] + (Math.log10(v) - a) * k, domain, range);
}

export const DAY = 86_400_000;
export const time = (iso: string): number => Date.parse(`${iso.length === 7 ? `${iso}-01` : iso}T00:00:00Z`);

export const steps = (from: number, to: number, by: number): number[] =>
  Array.from({ length: Math.floor((to - from) / by + 1e-9) + 1 }, (_, i) => Math.round((from + i * by) * 1e6) / 1e6);

/** 1-2-5 ticks inside a log domain. */
export function logTicks([lo, hi]: [number, number], multiples = [1, 2, 5]): number[] {
  const out: number[] = [];
  for (let e = Math.floor(Math.log10(lo)); e <= Math.ceil(Math.log10(hi)); e++)
    for (const m of multiples) {
      const v = m * 10 ** e;
      if (v >= lo * 0.999 && v <= hi * 1.001) out.push(Number(v.toPrecision(3)));
    }
  return out;
}

export const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));
