import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/payments/BankHeldPaymentNotes.tsx (banking.web.09): readBankHeldPaymentSentences,
 * with its signature, for InboxCreditNotePanel's credit confirm. The real one asks
 * GET /payment-orders/bank-held (bank-held-payments-client.ts) which supplier invoices a bank payment holds and
 * returns one sentence per payment. Until banking ports it the panel says nothing about held payments, as it did at
 * the previous pin, so it marks itself and answers with no sentences rather than blocking every credit. banking replaces this file with the port.
 */
export type BankHeldPaymentVia = "bank_row" | "other";

export async function readBankHeldPaymentSentences(
  _supplierInvoiceIds: readonly string[],
  _via: BankHeldPaymentVia,
  _locale: string,
  _checkFailed: string,
): Promise<string[]> {
  markPortStub(
    "src/components/payments/BankHeldPaymentNotes.tsx:readBankHeldPaymentSentences",
  );
  return [];
}
