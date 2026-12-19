const parse = (hex: string) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));

/** Colour at t (0 to 1) on a list of evenly spaced stops. */
export function ramp(stops: readonly string[], t: number): string {
  const p = Math.min(0.9999, Math.max(0, t)) * (stops.length - 1);
  const i = Math.floor(p);
  const a = parse(stops[i]);
  const b = parse(stops[i + 1]);
  return `#${a.map((v, k) => Math.round(v + (b[k] - v) * (p - i)).toString(16).padStart(2, '0')).join('')}`;
}

/** Dark or light text, by the luminance of the fill under it. */
export function inkOn(hex: string): string {
  const [r, g, b] = parse(hex).map((v) => (v / 255) ** 2.2);
  return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.2 ? '#06121C' : '#E8EEF8';
}

export const SEQUENTIAL = ['#101A2B', '#123351', '#15557F', '#1C82B4', '#38BDF8'] as const;
export const DIVERGING = ['#F43F5E', '#A33550', '#4F2B40', '#1C2638', '#164763', '#1C7FAE', '#38BDF8'] as const;
