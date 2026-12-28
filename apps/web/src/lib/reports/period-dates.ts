/**
 * Web copy of Accounted's src/lib/reports/period-dates.ts (reports.api.06), in part, with the TS bodies: a VAT period's
 * label and the räkenskapsår a yearly one names. The API's port is api/reports/period_dates.py.
 */
import type { MomsPeriod } from "@/types";

export type PeriodType = MomsPeriod;

const SWEDISH_MONTHS = [
  "Januari",
  "Februari",
  "Mars",
  "April",
  "Maj",
  "Juni",
  "Juli",
  "Augusti",
  "September",
  "Oktober",
  "November",
  "December",
] as const;

export function formatPeriodLabel(
  periodType: PeriodType,
  year: number,
  period: number,
): string {
  switch (periodType) {
    case "monthly":
      return `${SWEDISH_MONTHS[period - 1]} ${year}`;
    case "quarterly":
      return `Kvartal ${period} ${year}`;
    case "yearly":
      return `Helår ${year}`;
    default:
      return `${year}`;
  }
}

/**
 * The räkenskapsår a yearly VAT period names: the fiscal period that ends in
 * `year` (the key's year), the later one when an omläggning ends two in the
 * same year. Only periods that have started (`period_start <= today`) are
 * candidates, matching the räkenskapsår picker's list. Null when the company
 * has no such fiscal period yet.
 */
export function fiscalPeriodForVatYear<
  P extends { period_start: string; period_end: string },
>(periods: readonly P[], year: number, today: string): P | null {
  let match: P | null = null;
  for (const candidate of periods) {
    if (
      !candidate.period_end.startsWith(`${year}-`) ||
      candidate.period_start > today
    )
      continue;
    if (!match || candidate.period_end > match.period_end) match = candidate;
  }
  return match;
}
