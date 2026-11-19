/**
 * Stub for src/lib/invoices/payment-accounts.ts (invoicing, invoicing.api.07). The web copy of getErrorMessage
 * (lib/errors/get-error-message.ts) reads it for INVOICE_PAYMENT_ACCOUNT_MISSING, as services/api's
 * api.invoices.service stubs of the same names do, and the settings payment-account panel
 * (InvoicePaymentAccountsSettings, tenancy.web.01) reads the rest. INVOICE_PAYMENT_ACCOUNT_CURRENCIES is an owner-value
 * stub (RULINGS ruling 1: the TS's `= CURRENCIES`); invoicing replaces the function bodies with the real port.
 */
import { PortStub } from "@/lib/port-stub";
import {
  type CompanySettings,
  CURRENCIES,
  type Currency,
  type InvoicePaymentAccount,
} from "@/types";

/** payment-accounts.ts `Currency`: the invoice payment-account currencies (types/index.ts Currency). */
export type { Currency };

export const INVOICE_PAYMENT_ACCOUNT_CURRENCIES: readonly Currency[] =
  CURRENCIES;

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

export function isNonIbanCurrency(_currency: Currency): boolean {
  throw new PortStub("src/lib/invoices/payment-accounts.ts:isNonIbanCurrency");
}

export function bankCodeLabelKey(
  _currency: Currency,
): "routing_number" | "sort_code" | "bank_code" {
  throw new PortStub("src/lib/invoices/payment-accounts.ts:bankCodeLabelKey");
}

export function hasNonIbanForeignRouting(
  _account: Partial<InvoicePaymentAccount> | null,
): boolean {
  throw new PortStub(
    "src/lib/invoices/payment-accounts.ts:hasNonIbanForeignRouting",
  );
}

export function normalizeInvoicePaymentAccount(
  _account: Partial<InvoicePaymentAccount>,
): InvoicePaymentAccount {
  throw new PortStub(
    "src/lib/invoices/payment-accounts.ts:normalizeInvoicePaymentAccount",
  );
}

/** Stub for banking.api.05's web copy of cash-accounts/invoice-payee.ts isUsableInvoicePayee. */
export function hasUsableInvoicePaymentAccount(
  _account: InvoicePaymentAccount | null,
  _currency: Currency,
): boolean {
  throw new PortStub(
    "src/lib/invoices/payment-accounts.ts:hasUsableInvoicePaymentAccount",
  );
}

export function summarizeInvoicePaymentAccount(
  _account: InvoicePaymentAccount | null,
): string {
  throw new PortStub(
    "src/lib/invoices/payment-accounts.ts:summarizeInvoicePaymentAccount",
  );
}

export function printedLegacySekAccount(
  _company: CompanySettings,
): InvoicePaymentAccount | null {
  throw new PortStub(
    "src/lib/invoices/payment-accounts.ts:printedLegacySekAccount",
  );
}
