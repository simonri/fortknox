import { markPortStub } from "@/lib/port-stub";

/**
 * Stubs of Accounted's src/components/payments/BankHeldPaymentNotes.tsx (banking.web.09), with its signatures:
 * readBankHeldPaymentSentences for the credit confirms (InboxCreditNotePanel, the supplier invoice page), and
 * useBankHeldPaymentWarnings with BankHeldPaymentNotes for SupplierPaymentDialog. The real ones ask which supplier
 * invoices a bank payment holds (bank-held-payments-client.ts) and say one sentence per payment. Until banking ports
 * them they mark themselves and say nothing about held payments, as at the previous pin, rather than blocking every
 * credit and payment. banking replaces this file with the port.
 */
export type BankHeldPaymentVia = "bank_row" | "other";

/** src/lib/payments/orders/signed-payment.ts BankHeldPaymentWarning (banking.api.16), the fields the dialogs read. */
export interface BankHeldPaymentWarning {
  code: string;
  message_sv: string;
  message_en: string;
  supplier_invoice_id?: string;
  payment_order_id?: string;
}

export interface BankHeldPaymentWarnings {
  warnings: BankHeldPaymentWarning[];
  failed: boolean;
  /** The answer for the invoices asked about has not come yet. */
  pending: boolean;
}

const NOTHING_ASKED: BankHeldPaymentWarnings = {
  warnings: [],
  failed: false,
  pending: false,
};

export function useBankHeldPaymentWarnings(
  _supplierInvoiceIds: readonly string[],
  _via: BankHeldPaymentVia,
): BankHeldPaymentWarnings {
  markPortStub(
    "src/components/payments/BankHeldPaymentNotes.tsx:useBankHeldPaymentWarnings",
  );
  return NOTHING_ASKED;
}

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

export function BankHeldPaymentNotes(_props: {
  warnings: readonly BankHeldPaymentWarning[];
  failed?: boolean;
}) {
  markPortStub(
    "src/components/payments/BankHeldPaymentNotes.tsx:BankHeldPaymentNotes",
  );
  return null;
}
