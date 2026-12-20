/**
 * The row shape of Accounted's src/lib/inkorg/same-invoice.ts (documents.api.07), copied early by documents.api.06
 * because the Inkorg's items.ts names it (InkorgItem.same_invoice); the groups are computed on the server, and
 * documents.api.07 ports the rest of the file.
 */

/** What an open item's row says about the others read as the same invoice. */
export interface SameInvoice {
  /** The other items read as this invoice, oldest first. */
  item_ids: string[];
  /** The one of them registered as a supplier invoice or booked, when exactly one is. */
  handled_item_id: string | null;
}
