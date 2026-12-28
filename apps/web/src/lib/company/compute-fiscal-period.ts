/**
 * Web copy of Accounted's src/lib/company/compute-fiscal-period.ts, in part, with the TS bodies: the name a declared first
 * räkenskapsår carries (lib/tax/deadline-config.ts reads it).
 */

const FIRST_YEAR_NAME_SHAPE = /^Första räkenskapsåret \d{4}(?:\/\d{4})?$/;

/**
 * Whether a fiscal period carries the name computeFiscalPeriod gives a
 * declared first räkenskapsår. A renamed period no longer says so, and is
 * read like any other year.
 */
export function isDeclaredFirstFiscalYearName(
  name: string | null | undefined,
): boolean {
  return typeof name === "string" && FIRST_YEAR_NAME_SHAPE.test(name.trim());
}
