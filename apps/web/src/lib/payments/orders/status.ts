// Fortknox: web copy of the statuses (banking.web.09) and paymentOrderWaitsFor from Accounted's src/lib/payments/orders/status.ts (banking.api.16), copied by parties.delta.01 for the customer and supplier pages.
export const PAYMENT_ORDER_STATUSES = [
  "draft",
  "approved",
  "submitted",
  "awaiting_signature",
  "awaiting_second_signer",
  "accepted",
  "executed",
  "rejected",
  "cancelled",
  "failed",
] as const;

export type PaymentOrderStatus = (typeof PAYMENT_ORDER_STATUSES)[number];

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

/**
 * Signing statuses a finalised BankID leaves on its batch
 * (payment_order_batches.status): the person signed, and nothing in that
 * signing waits for them any more.
 */
export const SIGNING_FINISHED_BATCH_STATUSES: ReadonlySet<string> = new Set([
  "signed",
  "awaiting_second_signer",
]);

/**
 * How long the status sync keeps asking about a BankID the bank still reports
 * open, or cannot read: far past any BankID's own life. Past it the orders go
 * back to 'submitted', as every unfinished signing did before crm#1470, and
 * nothing is cancelled, since the bank never said the BankID failed. A
 * skattekonto payment unsigned this long no longer counts as on its way
 * (skattekonto-underway.ts). Here, not in sync.ts, so the browser can read it.
 */
export const UNANSWERED_SIGNING_MINUTES = 60;

/**
 * A signed payment the bank will pay on a later day (accepted, its execution
 * date more than SCHEDULED_PAYMENT_AHEAD_DAYS away) is asked about this
 * often, not on every status run: nothing happens to it at the bank before
 * its day unless someone cancels it there. Every other payment at the bank
 * is asked about on every run (isDueForStatusRead in sync.ts). Read on every
 * run, the planned payments were 105 of the 122 bank reads of a run on
 * 2026-11-12, some of them due in 2027, and the run grew by every payment
 * planned. Well inside the day after which a row says the bank has stopped
 * answering (BANK_SILENT_AFTER_MS, components/payments/payment-order-status.ts):
 * a planned payment never reads as silent between two reads. Here, not in
 * sync.ts, so the browser can read it.
 */
export const SCHEDULED_PAYMENT_READ_EVERY_MS = 6 * 60 * 60_000;
