/**
 * Initial fiscal-year scope resolution shared by FyPicker and
 * FiscalYearSelector. Pure so the restore rules (persisted choice, "all
 * years", newest started period, most recently ended period) can be tested
 * without React, and so both pickers cannot drift apart again.
 */

import { ALL_YEARS_VALUE } from "@/components/common/fiscal-year-storage";
import { hasEnded, todayIsoStockholm } from "@/lib/dates/iso";
import type { FiscalPeriod } from "@/types";

export type { FiscalPeriod };

/** Today's UTC calendar date as `YYYY-MM-DD` (Accounted's lib/dates/iso.ts todayIsoUtc). */
function todayIsoUtc(): string {
  return new Date().toISOString().slice(0, 10);
}

/**
 * The periods a year-end flow can close: ended (hasEnded: the last day has
 * passed), not closed, no closing entry yet. Oldest first, since accountants
 * close in order.
 *
 * Ported early by bookkeeping.delta.02 (the year-end page) ahead of ledger's
 * fiscal-scope.ts delta; row: docs/port/manifest/stubs/bookkeeping.csv.
 */
export function closableFiscalPeriods(
  periods: FiscalPeriod[],
  today: string = todayIsoStockholm(),
): FiscalPeriod[] {
  return periods
    .filter(
      (p) =>
        !p.is_closed && !p.closing_entry_id && hasEnded(p.period_end, today),
    )
    .sort((a, b) => a.period_start.localeCompare(b.period_start));
}

/** Newest first; optionally drops periods that have not started yet. */
export function prepareFiscalPeriods(
  periods: readonly FiscalPeriod[],
  hideFuturePeriods: boolean,
  today: string = todayIsoUtc(),
): FiscalPeriod[] {
  return periods
    .filter((p) => !hideFuturePeriods || p.period_start <= today)
    .sort((a, b) => b.period_start.localeCompare(a.period_start));
}

export interface FiscalScopeOptions {
  /** Whether "all years" (null) is a valid selection on this surface. */
  includeAllOption: boolean;
  /**
   * Filing surfaces: ignore the persisted choice and open on the most
   * recently ended period (only an ended year can be declared).
   */
  preferLatestEnded?: boolean;
  today?: string;
}

export interface FiscalScopePick {
  periodId: string | null;
  period: FiscalPeriod | null;
}

/**
 * What the picker should select on load, or null when nothing should be
 * auto-selected. `periods` must already be prepared (newest first);
 * `stored` is the raw persisted value for this company (or null).
 */
export function resolveInitialFiscalScope(
  periods: readonly FiscalPeriod[],
  stored: string | null,
  options: FiscalScopeOptions,
): FiscalScopePick | null {
  const newest = periods[0] ?? null;

  if (options.preferLatestEnded) {
    const today = options.today ?? todayIsoUtc();
    const pick = periods.find((p) => p.period_end < today) ?? newest;
    return pick ? { periodId: pick.id, period: pick } : null;
  }

  if (stored === ALL_YEARS_VALUE) {
    if (options.includeAllOption) return { periodId: null, period: null };
    return newest ? { periodId: newest.id, period: newest } : null;
  }

  if (stored) {
    const match = periods.find((p) => p.id === stored);
    if (match) return { periodId: match.id, period: match };
  }

  if (!options.includeAllOption && newest) {
    return { periodId: newest.id, period: newest };
  }

  return null;
}
