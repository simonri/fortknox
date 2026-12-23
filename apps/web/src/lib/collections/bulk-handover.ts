// Web copy of part of Accounted's src/lib/collections/bulk-handover.ts (invoicing.api.16), for the invoice list
// (invoicing.delta.02): which rows of the Förfallna view can be ticked. The dialog's half (bulkRow, bulkHoldReason,
// bulkToSend, runBulkSends and the rest) comes with invoicing.api.16, over the handover dialog's own helpers.
import { isCreditNoteDocument } from "@/lib/bookkeeping/credit-note-state";
import { isOverdueUnpaid } from "./invoice-entry";

export interface BulkListInvoice {
  id: string;
  status: string;
  due_date: string | null;
  remaining_amount?: number | null;
  document_type?: string | null;
  credited_invoice_id?: string | null;
  total?: number | null;
}

/**
 * A row the Förfallna view lets the person tick for "Skicka till inkasso":
 * a customer invoice still owed past its due date with no open case.
 */
export function bulkSendable(
  invoice: BulkListInvoice,
  context: { today: string; openCaseIds: ReadonlySet<string> },
): boolean {
  if (
    (invoice.document_type ?? "invoice") !== "invoice" ||
    isCreditNoteDocument(invoice)
  )
    return false;
  if (context.openCaseIds.has(invoice.id)) return false;
  return isOverdueUnpaid(invoice, context.today);
}
