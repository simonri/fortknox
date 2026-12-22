// Fortknox: web copy of the owed statuses of Accounted's src/lib/bookkeeping/matchable-statuses.ts (invoicing.api.07), copied by parties.delta.01 for the customer and supplier pages.
/** The statuses in which a customer still owes money on an invoice. */
export const OWED_INVOICE_STATUSES = [
  "sent",
  "overdue",
  "partially_paid",
] as const;

/** Whether the customer still owes on an invoice in this status. */
export function isOwedInvoiceStatus(
  status: string | null | undefined,
): boolean {
  return (OWED_INVOICE_STATUSES as readonly string[]).includes(status ?? "");
}
