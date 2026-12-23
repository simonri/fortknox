// Web copy of isSupplierInvoiceAttested from Accounted's src/lib/supplier-invoices/reported-status.ts
// (purchasing.api.11), copied by purchasing.delta.01 for stages.ts; the filters are server-side.

/**
 * The attest fact: the invoice carries an attest. Two shapes say so.
 * approved_at is the mark the attest service sets, and nothing clears it:
 * there is no un-attest, a rejection is only possible before the mark, and
 * the overdue flip, a due date edit and a payment undo all leave it alone.
 * The stored status 'approved' without a mark is the other shape: rows
 * inserted as 'approved', and rows a payment undo or an undone credit rested
 * there before both asked resolveUnsettledStatus (crm#2165). From there an
 * invoice can no longer be attested (canApproveSupplierInvoice refuses
 * 'approved'), so it is past the attest step for every reader.
 */
export function isSupplierInvoiceAttested(invoice: {
  status: string;
  approved_at?: string | null;
}): boolean {
  return !!invoice.approved_at || invoice.status === "approved";
}
