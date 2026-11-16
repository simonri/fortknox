/**
 * Stub for src/lib/invoices/payment-accounts.ts (invoicing, invoicing.api.07). The web copy of getErrorMessage
 * (lib/errors/get-error-message.ts) reads it for INVOICE_PAYMENT_ACCOUNT_MISSING, as services/api's
 * api.invoices.service stubs of the same names do; invoicing replaces the bodies with the real port.
 */
import { PortStub } from "@/lib/port-stub";

/** payment-accounts.ts `Currency`: the invoice payment-account currencies. */
export type Currency = string;

export function describeMissingInvoicePaymentAccount(_currency: Currency): {
  sv: string;
  en: string;
} {
  throw new PortStub(
    "src/lib/invoices/payment-accounts.ts:describeMissingInvoicePaymentAccount",
  );
}

export function isInvoicePaymentAccountCurrency(
  _value: unknown,
): _value is Currency {
  throw new PortStub(
    "src/lib/invoices/payment-accounts.ts:isInvoicePaymentAccountCurrency",
  );
}
