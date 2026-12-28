/**
 * The shapes POST /import/sie/append-plan answers with: the types of Accounted's src/lib/import/sie-append.ts, whose
 * planning is the API's (import_export.web.01).
 */

export type SIEAppendVerdict =
  | "present"
  | "conflict"
  | "possible_duplicate"
  | "new";

export interface SIEAppendVoucher {
  sourceOrdinal: number;
  /** The voucher's source reference ("A12"; "#5" without a number). */
  sourceId: string;
  date: string;
  description: string;
  /** Sum of the debits, kronor. */
  amount: number;
  verdict: SIEAppendVerdict;
  /** Booked as (after the series map). */
  series: string;
  /** The booked verifikat it matched (present, conflict, possible_duplicate). */
  matchedVoucher: string | null;
  /** Carries a year-end line (88xx, 89xx or the form's result account). */
  yearEnd: boolean;
}

export interface SIEAppendSeries {
  /** The series the file's vouchers would be booked in (the file's own, or voucherSeries, default B, for series-less ones). */
  source: string;
  /** The series they are booked in. */
  target: string;
  /** The year already uses `source`. */
  exists: boolean;
  vouchers: number;
}

export interface SIEAppendRefusal {
  code:
    | "SIE_IMPORT_APPEND_NO_BASE"
    | "SIE_IMPORT_APPEND_CONFLICT"
    | "SIE_IMPORT_APPEND_OPENING_BALANCE_DIFFERS"
    | "SIE_IMPORT_APPEND_INVALID_VOUCHERS"
    | "SIE_IMPORT_APPEND_NOTHING_NEW"
    | "SIE_IMPORT_PERIOD_LOCKED";
  /** Finished Swedish sentence naming what is in the way. */
  message: string;
  details: Record<string, unknown>;
}

export interface SIEAppendPlan {
  fiscalPeriodId: string | null;
  baseImportId: string | null;
  fiscalYear: { start: string; end: string } | null;
  counts: {
    total: number;
    present: number;
    conflicts: number;
    possibleDuplicates: number;
    new: number;
    toAdd: number;
  };
  /** Every voucher that is not already booked, in file order (at most LIST_LIMIT). */
  vouchers: SIEAppendVoucher[];
  vouchersTruncated: boolean;
  series: SIEAppendSeries[];
  /** The series the year already uses: where a new series can be mapped to. */
  yearSeries: string[];
  /** Swedish. */
  warnings: string[];
  refusal: SIEAppendRefusal | null;
}
