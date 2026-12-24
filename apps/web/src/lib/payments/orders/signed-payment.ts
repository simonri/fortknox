// Web copy of the client-safe types of Accounted's src/lib/payments/orders/signed-payment.ts (server port: services/api/src/api/transactions/payments/order_signed_payment.py), for the bank payment components (banking.web.09).

/** lib/operations/types.ts OperationWarning: a warning in both languages. */
interface OperationWarning {
  code: string;
  message_sv: string;
  message_en: string;
}

/**
 * How the invoice is about to be settled: with a bank row, which may be the
 * held payment itself arriving, or another way (a payment registered by hand,
 * an existing verifikat, a credit), which a signed payment refuses
 * (SI_BANK_PAYMENT_UNDER_WAY).
 */
export type BankHeldPaymentVia = "bank_row" | "other";

/**
 * A warning about a payment the bank holds, naming the order and its invoice,
 * so a client can act on it (POST /payment-orders/{id}/cancel) and a dialog
 * can keep it beside the invoice it is about. The warning that the check could
 * not run names neither.
 */
export interface BankHeldPaymentWarning extends OperationWarning {
  payment_order_id?: string;
  supplier_invoice_id?: string;
}
