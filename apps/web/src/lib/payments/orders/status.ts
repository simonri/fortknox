// Fortknox: web copy of paymentOrderWaitsFor from Accounted's src/lib/payments/orders/status.ts (banking.api.16), copied by parties.delta.01 for the customer and supplier pages.
export type PaymentOrderWaitsFor = "approval" | "signature";

/**
 * What an order waits for from a person before the bank gets it; null once
 * it has gone to the bank, and when it is closed. An open order covers its
 * invoice whatever it waits for (isOpenPaymentOrder: no second payment), so
 * "is it open" never answered "is anyone asked to do something": an order an
 * agent prepared read as I betalning on its invoice and had no row in Att
 * göra (crm#1925). One reading for the supplier invoice list's marker
 * (lib/supplier-invoices/stages.ts openPaymentMarker) and the Att göra row
 * (unsigned-payments.ts).
 */
export function paymentOrderWaitsFor(order: {
  status: string;
}): PaymentOrderWaitsFor | null {
  if (order.status === "draft") return "approval";
  if (order.status === "approved") return "signature";
  return null;
}
