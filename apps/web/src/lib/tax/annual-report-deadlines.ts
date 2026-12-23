// Stub of Accounted's src/lib/tax/annual-report-deadlines.ts (tax.api.04) for the årsredovisning page
// (bookkeeping.delta.01): the two month counts as owner values (RULINGS 1), deadlineAfterYearEnd throws. Tax replaces
// it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import { PortStub } from "@/lib/port-stub";

export const ANNUAL_MEETING_MONTHS = 6;
export const BOLAGSVERKET_FILING_MONTHS = 7;

/** The same limit as an ISO date, for a räkenskapsår ending on `periodEnd` (YYYY-MM-DD). */
export function deadlineAfterYearEnd(
  _periodEnd: string,
  _months: number,
): string {
  throw new PortStub(
    "src/lib/tax/annual-report-deadlines.ts:deadlineAfterYearEnd",
  );
}
