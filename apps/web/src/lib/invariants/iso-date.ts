import { isValid } from "date-fns/isValid";
import { parseISO } from "date-fns/parseISO";
/**
 * ISO calendar date format (`YYYY-MM-DD`): ISO_DATE_RE of Accounted's src/lib/invariants/iso-date.ts (platform,
 * services/api api.common.invariants), copied for RegisterExpenseDialog (integrations_core.web.04).
 *
 * Accounting dates are exchanged and stored as `YYYY-MM-DD`, never as a locale format and never as a timestamp.
 */

/** `YYYY-MM-DD` shape. Does not check that the date exists. */
export const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

// Copied by banking.web.02 (the transactions page dialogs validate dates with isSaneDateString).

/** Message for the stricter {@link isSaneDateString} rule. */
export const SANE_DATE_MESSAGE =
  "Invalid or out-of-range date (expected YYYY-MM-DD, year 1900-2100)";

/** Earliest year accepted for a user-entered date. */
export const SANE_DATE_MIN_YEAR = 1900;

/** Latest year accepted for a user-entered date. */
export const SANE_DATE_MAX_YEAR = 2100;

/** True when the input has `YYYY-MM-DD` shape. */
export function isIsoDateShaped(raw: string | null | undefined): boolean {
  return typeof raw === "string" && ISO_DATE_RE.test(raw);
}

/**
 * Strict ISO date validation for user-entered dates: correct shape, a date that
 * actually exists, and a plausible year.
 *
 * Rejects impossible dates (`2024-13-40`, `2026-02-31`) and absurd years. The
 * year bound exists because a mistyped or misparsed date most often lands far
 * outside it, and an accounting date in year 0202 silently creates a fiscal
 * period nobody can close.
 */
export function isSaneDateString(s: string): boolean {
  if (!ISO_DATE_RE.test(s)) return false;
  const d = parseISO(s);
  return (
    isValid(d) &&
    d.getFullYear() >= SANE_DATE_MIN_YEAR &&
    d.getFullYear() <= SANE_DATE_MAX_YEAR
  );
}
