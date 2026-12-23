// Part of Accounted's src/lib/invoices/delivery-recipient-statuses.ts (the API port is
// services/api/src/api/invoices/delivery_recipient_statuses.py): isDestructiveDeliveryStatus and
// showsRecipientBreakdown, which the invoice detail page's delivery history reads.

const DESTRUCTIVE_STATUSES = new Set<string>([
  "bounced",
  "failed",
  "suppressed",
]);

import type { InvoiceDeliveryRecipientStatuses } from "@/types";

/** The outcomes that mean the invoice did not arrive. */
export function isDestructiveDeliveryStatus(
  status: string | null | undefined,
): status is "bounced" | "failed" | "suppressed" {
  return !!status && DESTRUCTIVE_STATUSES.has(status);
}

/**
 * Whether the per-recipient list adds anything to the overall status. With
 * several recipients it always does. With one, it only repeats the overall
 * status, unless the two differ (a forward target bounced while the listed
 * recipient's server accepted the mail).
 */
export function showsRecipientBreakdown(
  overall: string,
  statuses: InvoiceDeliveryRecipientStatuses,
  recipientCount: number,
): boolean {
  const reported = Object.values(statuses);
  if (reported.length === 0) return false;
  if (recipientCount > 1) return true;
  return reported.some((outcome) => outcome?.status !== overall);
}
