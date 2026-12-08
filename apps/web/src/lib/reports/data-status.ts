// Web copy of Accounted's src/lib/reports/data-status.ts (reports.api.04), types only: the report data hooks
// (lib/reports/report-data.ts, web_shell.web.07) carry a route's data_status beside its data before reports lands.
// The builder is server code and stays with reports, which replaces this file and closes the row in
// stubs/web_shell.csv.

/**
 * How far a report's numbers can be trusted, returned next to the numbers.
 *
 * A report tool used to answer "what is our result?" with a bare figure even
 * when half the month's bank rows had no verifikat, the bank feed had not
 * synced for a week, or the company uses kontantmetoden. Agents then rebuilt
 * the figure from raw journal lines or presented a preliminary number as
 * final. Every signal below already existed in a separate tool or resource;
 * this puts them on the report itself, over the report's own date range.
 *
 * Company-wide by design: on a report filtered by dimensions (kostnadsställe,
 * projekt) or an account range, every count still covers the whole company
 * over the date range, not only the filtered slice. An unbooked bank row
 * carries no dimension or account yet, so it cannot be attributed to a slice.
 *
 * Only signals that can change a figure belong here. A missing underlag does
 * not (the verifikat is already in the numbers); it stays in
 * gnubok_vat_close_check, and the attention resource lists the unmatched
 * receipts and unlinked documents.
 */
export interface ReportDataStatus {
  computed_at: string;
  /** The date range the counts below cover (the report's effective range). */
  range: { from: string; to: string };
  period: {
    period_id: string;
    name: string;
    /** State of the range end: closed period, locked (period or company lock date), or open. */
    status: "open" | "locked" | "closed";
    /** YYYY-MM-DD: the date the period was locked, or the company lock date when that is what locks the range. */
    lock_date: string | null;
  };
  accounting_method: "accrual" | "cash" | null;
  /** Bank rows dated in the range with no verifikat (lib/transactions/unbooked.ts). */
  unbooked_transactions: number;
  /** Draft journal entries dated in the range: not posted, not in the figures. */
  draft_entries: number;
  bank: {
    /** 'active': at least one live connection; 'stopped': only error or expired ones; null: no feed. */
    feed_status: "active" | "stopped" | null;
    /**
     * active: the OLDEST last sync among the active connections (the stalest
     * live feed). stopped: the NEWEST among the error/expired ones (where the
     * data ends). null when no such connection ever synced.
     */
    last_sync_at: string | null;
    /**
     * True when bank rows the report's range covers are missing: the range
     * reaches past last_sync_at and the feed has stopped, or is active but
     * older than STALE_SYNC_HOURS. The same test as the bank feed caveat, so a
     * screen reading the flag and an agent reading the caveat agree.
     */
    stale: boolean;
    /** Earliest sign-off date across the company's bank accounts; null when any is unsigned or there are none. */
    reconciled_through: string | null;
  };
  /** True when the figures can still change: open range, unbooked rows or drafts. */
  preliminary: boolean;
  /** Short sentences for the agent to draw on; mention the ones relevant to the question. */
  caveats: string[];
}

export type ReportDataStatusResult =
  | ReportDataStatus
  | { unavailable: true; reason: string };
