/**
 * The browser's half of Accounted's src/lib/transactions/booking-duplicate-detection.ts: its BookedDuplicateCandidate
 * type, the shape a TRANSACTION_BOOK_POSSIBLE_DUPLICATE error carries to JournalEntryForm, DuplicateBookingDialog and
 * the batch reducer (batch-duplicates.ts). Copied as the TS spells it. The detector itself runs server side
 * (services/api/src/api/transactions/booking_duplicate.py).
 */

/** An already-booked transaction OR voucher that looks like the same real movement. */
export interface BookedDuplicateCandidate {
  /**
   * The already-booked twin TRANSACTION, or `null` when the duplicate is a
   * ledger-only voucher (a payment/payout booked straight to the cash account
   * with no transaction row behind it: see detectLedgerDuplicateVoucher).
   */
  transaction_id: string | null;
  /** Its verifikat. */
  journal_entry_id: string;
  /** Human label, e.g. "A142" (voucher_series + voucher_number). */
  voucher_label: string;
  entry_date: string;
  description: string | null;
  /** ALWAYS a SEK figure or null, NEVER a foreign number. */
  amount: number | null;
  /** The 19xx settlement account of the voucher leg that matched (ledger-detected candidates). */
  account_number: string | null;
  /** The sibling row's own denomination when it is not SEK. */
  currency: string | null;
  amount_in_currency: number | null;
  /** Whether the candidate's kr figure is fully established. */
  amount_verified: boolean;
  /** Why the kr figure could not be fully established. Null whenever `amount_verified`. */
  unverified_reason: "transaction_missing_sek_value" | null;
}
