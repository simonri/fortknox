/**
 * Copy of Accounted's src/lib/bookkeeping/vat-entries.ts, in part: REVERSE_CHARGE_VAT_ACCOUNTS and
 * isReverseChargeVatAccount, which the template library and template families need in the browser (copied by
 * bookkeeping.api.08; the server-side port is services/api/src/api/bookkeeping/vat_entries.py).
 */

/**
 * Fiktiv-moms VAT accounts: self-assessed output VAT for reverse charge (2614/2624/2634) and import (2615/2625/2635),
 * plus the offsetting calculated input legs (2645 EU/non-EU, 2647 domestic RC). The transaction total IS the tax
 * base, so the amount booked here is total × rate added on top, never rate/(1+rate) extracted.
 */
export const REVERSE_CHARGE_VAT_ACCOUNTS: ReadonlySet<string> = new Set([
  "2614",
  "2624",
  "2634",
  "2615",
  "2625",
  "2635",
  "2645",
  "2647",
]);

export function isReverseChargeVatAccount(account: string): boolean {
  return REVERSE_CHARGE_VAT_ACCOUNTS.has(account);
}
