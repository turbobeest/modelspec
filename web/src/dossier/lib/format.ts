import type { Measured, MissingState } from '../data/types';

export const usd = (v: number): string =>
  v >= 100 ? `$${v.toFixed(0)}` : v >= 0.995 ? `$${v.toFixed(2)}` : v >= 0.0995 ? `$${v.toFixed(2)}` : v >= 0.00995 ? `$${v.toFixed(3)}` : `$${v.toPrecision(2)}`;

export const price = (v: number): string => `$${v >= 1 || v === 0 ? v.toFixed(2) : v.toFixed(v < 0.1 ? 3 : Number.isInteger(v * 100) ? 2 : 3)}`;

export const pm = (v: number, digits = 1): string => `±${v.toFixed(digits)}`;

export const signed = (v: number, digits = 1): string => `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(digits)}`;

export const ordinal = (n: number): string => {
  const tens = n % 100;
  const suffix = tens >= 11 && tens <= 13 ? 'th' : (['th', 'st', 'nd', 'rd'][n % 10] ?? 'th');
  return `${n}${suffix}`;
};

export const rankSpan = (best: number, worst: number): string => (best === worst ? `${best}` : `${best} to ${worst}`);

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

export const day = (iso: string): string => `${Number(iso.slice(8, 10))} ${MONTHS[Number(iso.slice(5, 7)) - 1]} ${iso.slice(0, 4)}`;
export const monthYear = (iso: string): string => `${MONTHS[Number(iso.slice(5, 7)) - 1]} ${iso.slice(0, 4)}`;
export const monthName = (iso: string): string => MONTHS[Number(iso.slice(5, 7)) - 1];

export const MISSING: Record<MissingState, string> = {
  unverified: 'Unverified',
  not_disclosed: 'Not disclosed',
  not_applicable: 'Not applicable',
};

export const show = (m: Measured, digits = 1): string => (m.state === 'measured' ? m.value.toFixed(digits) : MISSING[m.state]);

export function list(names: string[], joiner = 'and'): string {
  if (names.length < 2) return names.join('');
  return `${names.slice(0, -1).join(', ')} ${joiner} ${names[names.length - 1]}`;
}

export const plural = (n: number, one: string, many = `${one}s`): string => `${n} ${n === 1 ? one : many}`;

const SMALL = ['no', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine'];
export const word = (n: number): string => SMALL[n] ?? String(n);
