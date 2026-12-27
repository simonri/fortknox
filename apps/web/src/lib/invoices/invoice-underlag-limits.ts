// Web copy of what the invoice page's Underlag section reads of Accounted's src/lib/invoices/invoice-underlag-limits.ts
// and invoice-underlag.ts (invoicing.web.09).

/** Documents one call may attach. */
export const MAX_UNDERLAG_PER_CALL = 25;

export interface InvoiceUnderlag {
  document_id: string;
  file_name: string;
  mime_type: string | null;
  file_size_bytes: number | null;
  /** The verifikat the document is underlag of in its own right, if any. Never changed by a link. */
  journal_entry_id: string | null;
  /** That verifikat's number, e.g. "A12". */
  voucher: string | null;
  /** When the document reached the archive. */
  document_created_at: string | null;
  /** When it was linked to this invoice. */
  attached_at: string;
}
