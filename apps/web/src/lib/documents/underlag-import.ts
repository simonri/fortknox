/**
 * The import plan POST /import/documents/preview answers: the types of Accounted's
 * src/lib/documents/underlag-import.ts, which the underlag wizard reads. The planning itself is
 * api.documents.underlag_import.
 */
export type UnderlagPlanStatus =
  /** Exactly one open verifikat: safe to pre-select. */
  | "matched"
  /** Resolved, but the filename gave no series: a human confirms the pick. */
  | "needs_confirmation"
  /** The ref exists in several fiscal years: the user picks which one. */
  | "ambiguous"
  /** The only candidate sits in a closed or locked period: the DB will refuse. */
  | "period_locked"
  /** Parsed a ref, but no migrated verifikat carries it. */
  | "no_match"
  /** The filename carries no readable voucher reference. */
  | "unparsed";

export interface UnderlagPlanCandidate {
  journal_entry_id: string;
  /** Our own label after renumbering, e.g. `A47`. */
  voucher_label: string | null;
  /** The label the source system used, i.e. what the filename says, e.g. `A31`. */
  source_voucher_label: string | null;
  entry_date: string;
  description: string | null;
  period_locked: boolean;
}

export interface UnderlagPlanRow {
  file_name: string;
  status: UnderlagPlanStatus;
  parsed_ref: { series: string | null; number: number } | null;
  /** The single resolved target, when there is exactly one. */
  journal_entry_id: string | null;
  /** Every candidate, so an ambiguous row can be resolved by hand. */
  candidates: UnderlagPlanCandidate[];
}

export interface UnderlagPlanSummary {
  total: number;
  matched: number;
  needs_confirmation: number;
  ambiguous: number;
  period_locked: number;
  no_match: number;
  unparsed: number;
}

export interface UnderlagPlan {
  rows: UnderlagPlanRow[];
  summary: UnderlagPlanSummary;
  /** The fiscal year every row in this plan was resolved against. */
  fiscal_period_id: string;
  /**
   * True when the SELECTED fiscal year holds no migrated entry carrying a
   * source voucher ref. Either that year was never imported from SIE, or the
   * import predates the columns (added 2026-04-21 and never backfilled), in
   * which case filename matching cannot work for it at all and the UI must say
   * so instead of showing 400 misses. Often it just means the wrong year is
   * selected, which is the first thing worth telling the user.
   */
  no_source_refs: boolean;
}
