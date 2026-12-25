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
  /**
   * Set only by detectCoveringVoucher: the candidate is not the same movement
   * but a samlingsverifikat entered outside the feed that books the row's
   * account, in the row's direction, for a period holding the row's day, and
   * still has at least the row's amount that no transaction is linked to
   * (issue #101). `amount` is then what the verifikat books on the account
   * in that direction, never a figure for the row. Absent on every
   * same-movement candidate.
   */
  covering?: CoveringVoucherFacts;
}

/** What a covering samlingsverifikat holds on the row's account (kr, positive). */
export interface CoveringVoucherFacts {
  /** What the verifikat books on the account in the row's direction. */
  booked: number;
  /** What transactions already linked to it hold of that. */
  held: number;
  /** booked - held: the part no transaction is linked to, at least the row's amount. */
  unlinked: number;
}
