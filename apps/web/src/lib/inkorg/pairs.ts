/**
 * The pairing shapes of Accounted's src/lib/inkorg/pairs.ts (documents.api.07), copied early by documents.api.06
 * because the Inkorg's items.ts names them (InkorgItem.pairing); the pairing itself is computed on the server, and
 * documents.api.07 ports the rest of the file.
 */

/** What made the two one purchase. */
export type PairBasis = "invoice_number" | "supplier_amount_date";

/** An invoice and its receipt, both still in the inbox (or the invoice registered and unpaid). */
export type PurchasePair =
  | { role: "invoice"; receipt_item_id: string; basis: PairBasis }
  | { role: "receipt"; invoice_item_id: string; basis: PairBasis };

/**
 * An open half whose other half is booked already (pairWithBookedHalves):
 * it belongs on that booking as one more underlag, never a booking of its
 * own. The list adds where that booking is (its verifikat, the voucher label
 * and whether its period is locked).
 */
export interface BookedCompanion {
  role: "booked_companion";
  /** The booked half: the invoice or the receipt this one came with. */
  booked_item_id: string;
  booked_kind: "invoice" | "receipt";
  basis: PairBasis;
  /** The verifikat the booked half is on, when the list could read it. */
  journal_entry_id?: string | null;
  /** Its voucher label (A12), when read. */
  voucher?: string | null;
  /** Its period is closed or locked: no document can be added there. */
  locked?: boolean;
}

/** The pair as a list row carries it (GET /items `pairing`). */
export type InboxPairing = PurchasePair | BookedCompanion;
