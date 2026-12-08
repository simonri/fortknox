/**
 * Stub of Accounted's src/lib/vat/vat-number.ts (vat.api.01): normalizeVatNumber with its TS body, for
 * lib/expenses/expense-claim-vat.ts. vat takes the file over when its web side lands.
 */

/**
 * Normalise raw user/provider input to the canonical spaceless, uppercase form.
 * Strips whitespace and hyphens (e.g. "se 556677-8899 01" → "SE556677889901").
 */
export function normalizeVatNumber(raw: string): string {
  return raw.replace(/[\s-]/g, "").toUpperCase();
}
