/** The two sentences for a fact that cannot exist for a model's class. Components call these; the words live only here. */
export function notApplicableLine(label: string, reason: string): string {
  return `${label} does not apply to this model: ${reason}.`;
}

export function noCreditLine(label: string): string {
  return `${label} does not apply to this model, so it earned no credit for that preference.`;
}

export function noWeightLine(): string {
  return "not applicable, so it earns nothing here";
}

/** A fact the vocabulary says applies to no model in the lineup (`of` is 0). */
export function appliesToNoModelLine(): string {
  return "does not apply to any model in the lineup";
}
