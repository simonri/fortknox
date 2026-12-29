/**
 * The shapes POST /import/bank-file/deposit-specification answers with: the types of Accounted's
 * src/lib/import/bgmax/attach.ts, whose attachment is the API's (api.sie.bgmax.attach).
 */

export interface DepositOutcome {
  date: string;
  amount: number;
  /** The receiving bankgiro; null when the source names none for the deposit. */
  bankgiro: string | null;
  payments: number;
  status: "matched" | "no_row" | "ambiguous";
  /** The bank row the deposit attached to (status 'matched'). */
  transaction_id: string | null;
  /** Payments that got an open customer invoice suggested. */
  suggested: number;
}

export interface AttachSummary {
  /** True when the split was written; false for a preview. */
  applied: boolean;
  deposits: number;
  payments: number;
  matched_deposits: number;
  matched_payments: number;
  /** Payments that got an open customer invoice suggested (applied only). */
  suggested_payments: number;
  /** Rows whose payments all resolved: ready for one batch allocation, or one single match (applied only). */
  ready_rows: number;
  /**
   * Rows booked against their invoices on upload, every payment naming its
   * invoice by OCR, where the company switched auto_book_customer_payments
   * on (applied only). Not counted in ready_rows.
   */
  booked_rows: number;
  no_row: number;
  ambiguous: number;
  outcomes: DepositOutcome[];
}
