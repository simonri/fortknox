import type { Invoice } from "@/types";

/**
 * Web copy, in part, of Accounted's src/lib/invoices/build-credit-note.ts (invoicing; the API's port is
 * services/api/src/api/invoices/build_credit_note.py), copied by invoicing.web.06 for CreditNoteEditor:
 * creditNoteOriginalReference and creditNoteNumber, verbatim. buildCreditNoteFields runs in the API, behind the credit
 * page's voucher preview (POST /invoices/editor/credit-note-voucher-preview) and its PDF preview.
 *
 * The kreditfaktura of an issued invoice, as POST /api/invoices creates it
 * (createCreditNote) and as the editor previews it before it exists: one
 * derivation, so the preview prints exactly the credit note that is created.
 */

/** The original's number the credit note refers to (ML 17 kap 22-23 §§). */
export function creditNoteOriginalReference(
  original: Pick<Invoice, "invoice_number" | "external_invoice_number">,
): string | null {
  // Self-billed originals have invoice_number null by design (the DB
  // constraint invoices_self_billed_numbering enforces it); their number
  // lives in external_invoice_number (issue #1820).
  return original.invoice_number ?? original.external_invoice_number ?? null;
}

/** The credit note's own number: deterministic, so a retry reuses it. */
export function creditNoteNumber(originalReference: string): string {
  return `KR-${originalReference}`;
}

/**
 * A credit note's amount for one of the original's: the same amount with the
 * opposite sign, so the kreditfaktura takes back exactly what the original
 * charged, row by row. A row the original books as a reduction (a rabatt, an
 * öresavrundning downwards) is added back, not taken off a second time
 * (accounted#58). Zero and a missing amount give 0, never -0. Header and rows
 * (buildCreditNoteItem) both go through it: one rule.
 */
export function creditedAmount(amount: number | null | undefined): number {
  const value = Number(amount ?? 0);
  return value === 0 ? 0 : -value;
}
