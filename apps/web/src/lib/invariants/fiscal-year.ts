/**
 * isFiscalYear of Accounted's src/lib/invariants/fiscal-year.ts (platform, services/api api.common.invariants.fiscal_year),
 * copied for the invoice editor's ROT/RUT yearly ceiling (invoicing.web.04).
 *
 * Four-digit calendar year, as used for räkenskapsår keys. The bound is deliberately loose: Accounted holds historical
 * räkenskapsår from SIE imports going back decades and must accept future years for planning, so this validates the
 * shape and a sane range, not a business rule.
 */

/** Exactly four digits. Identical to the account-number shape by coincidence, not by meaning. */
export const FISCAL_YEAR_RE = /^\d{4}$/;

/** Lower bound: earlier years are certainly a typo, not an imported räkenskapsår. */
export const FISCAL_YEAR_MIN = 1900;

/** Upper bound: generous enough for forward planning, tight enough to catch a mistyped account number. */
export const FISCAL_YEAR_MAX = 2200;

/** True when the input is four digits inside the accepted range. */
export function isFiscalYear(raw: string | number | null | undefined): boolean {
  if (raw === null || raw === undefined) return false;
  const s = typeof raw === "number" ? String(raw) : raw;
  if (!FISCAL_YEAR_RE.test(s)) return false;
  const n = Number.parseInt(s, 10);
  return n >= FISCAL_YEAR_MIN && n <= FISCAL_YEAR_MAX;
}
