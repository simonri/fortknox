// The part of Accounted's src/lib/cash-accounts/invoice-payment-accounts.ts the browser reads (the rest:
// services/api/src/api/invoices/payment_accounts.py).

import type { InvoicePaymentAccount } from "@/types";

/** The fields of an invoice payment account: where a customer pays an invoice. */
export const PAYMENT_FIELDS: readonly (keyof InvoicePaymentAccount)[] = [
  "bank_name",
  "clearing_number",
  "account_number",
  "bankgiro",
  "plusgiro",
  "swish",
  "iban",
  "bic",
  "bank_code",
  "foreign_account_number",
];
