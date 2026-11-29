// Part of Accounted's src/lib/invoices/delivery-recipient-statuses.ts (the API port is
// services/api/src/api/invoices/delivery_recipient_statuses.py): isDestructiveDeliveryStatus, which the invoice
// detail page's delivery history reads (invoicing.web.03).

const DESTRUCTIVE_STATUSES = new Set<string>([
  "bounced",
  "failed",
  "suppressed",
]);

/** The outcomes that mean the invoice did not arrive. */
export function isDestructiveDeliveryStatus(
  status: string | null | undefined,
): status is "bounced" | "failed" | "suppressed" {
  return !!status && DESTRUCTIVE_STATUSES.has(status);
}
