/**
 * The web half of Accounted's src/lib/supplier-invoices/credit-target.ts: the shape of the credit-target answer that
 * the credit-note rail (InboxCreditNotePanel) renders, as the TS wrote it. The resolution itself runs on the API
 * (services/api/src/api/supplier_invoices/credit_target.py, purchasing.api.02); the browser never imported it.
 */

export interface CreditTargetCandidate {
  supplier_invoice_id: string;
  supplier_invoice_number: string | null;
  arrival_number: number | null;
  supplier_id: string;
  supplier_name: string | null;
  invoice_date: string;
  status: string;
  currency: string;
  total: number;
}

/**
 * - matched: one invoice, and the credit note is for its whole amount.
 * - partial: one invoice, but the credit note is for less than its total.
 * - amount_differs: one invoice, but the amount could not be read, exceeds
 *   the invoice or is in another currency.
 * - already_credited: the referenced invoice is credited already.
 * - ambiguous: several invoices fit; candidates holds them.
 * - none: nothing fits; candidates holds the supplier's invoices that can
 *   still be credited, for a person to pick from.
 */
export type CreditTargetStatus =
  | "matched"
  | "partial"
  | "amount_differs"
  | "already_credited"
  | "ambiguous"
  | "none";

export interface CreditTargetResolution {
  status: CreditTargetStatus;
  matched_on: "invoice_number" | "supplier_amount" | null;
  invoice: CreditTargetCandidate | null;
  candidates: CreditTargetCandidate[];
  /** The credit note's amount as a positive figure; null when not read. */
  credit_total: number | null;
}
