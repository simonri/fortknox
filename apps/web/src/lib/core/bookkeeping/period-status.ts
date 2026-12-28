/**
 * Web copy of Accounted's src/lib/core/bookkeeping/period-status.ts, in part, with the TS bodies: the pure verdict for
 * one date from the two facts the DB triggers read, for lib/vat/filed-period-lock.ts. The reads are the API's.
 */

export type PeriodStatusValue = "open" | "locked" | "closed";

export interface PeriodStatusForDate {
  period_id: string | null;
  status: PeriodStatusValue;
  /**
   * For `locked` status: either the period's `locked_at` timestamp (ISO) or the
   * company-wide `bookkeeping_locked_through` date (ISO), whichever applies.
   * `null` for open/closed, and `null` when `lookup_failed` is true.
   */
  lock_date: string | null;
}

/** The layer that decided a `locked` verdict. */
export type PeriodLockLayer = "company_lock_date" | "fiscal_period";

/** The verdict of resolvePeriodStatusForDate with the layer that decided it. */
export interface PeriodLockForDate {
  status: PeriodStatusForDate;
  /** Null when the date is open or the lookup failed. */
  layer: PeriodLockLayer | null;
}

/** What the verdict reads of a fiscal period (the period covering a date). */
export interface PeriodLockFacts {
  id: string;
  is_closed?: boolean | null;
  locked_at?: string | null;
}

/**
 * The verdict for one date from the two facts the DB triggers read: the
 * company lock date and the fiscal period covering the date (null when none
 * does). The one definition: resolvePeriodLockForDate reads the facts for one
 * date and answers through this, the batch read below does the same for many
 * dates, and a caller that already holds the facts (the lines of a bulk
 * retag, lib/dimensions/retag-lock.ts) asks it per date without a query each.
 */
export function periodLockVerdict(
  date: string,
  lockThrough: string | null,
  period: PeriodLockFacts | null,
): PeriodLockForDate {
  // Layer 1: company-wide lock date.
  if (lockThrough && date <= lockThrough) {
    return {
      status: {
        period_id: period?.id ?? null,
        status: "locked",
        lock_date: lockThrough,
      },
      layer: "company_lock_date",
    };
  }
  // Layer 2: fiscal period status.
  if (!period) {
    // No covering period: treated as open at this layer; the engine's own
    // ensure-period helper will create one. Agents should still warn the user.
    return {
      status: { period_id: null, status: "open", lock_date: null },
      layer: null,
    };
  }
  if (period.is_closed) {
    return {
      status: { period_id: period.id, status: "closed", lock_date: null },
      layer: "fiscal_period",
    };
  }
  if (period.locked_at) {
    return {
      status: {
        period_id: period.id,
        status: "locked",
        lock_date: period.locked_at,
      },
      layer: "fiscal_period",
    };
  }
  return {
    status: { period_id: period.id, status: "open", lock_date: null },
    layer: null,
  };
}
