import { PortStub } from "@/lib/port-stub";
import type {
  CashAccount,
  CashAccountPayeeFields,
  Currency,
  InvoicePaymentAccount,
} from "@/types";

/**
 * Stub of Accounted's src/lib/cash-accounts/invoice-payee.ts (banking.api.05) cashAccountPayee and
 * isUsableInvoicePayee, which the settings payment-account panel (InvoicePaymentAccountsSettings, tenancy.web.01)
 * calls per cash account; banking replaces them with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export type CashAccountPayeeSource = Omit<CashAccountPayeeFields, "iban"> & {
  payee_iban: string | null;
};

export function cashAccountPayee(
  _account: CashAccountPayeeSource,
): InvoicePaymentAccount {
  throw new PortStub("src/lib/cash-accounts/invoice-payee.ts:cashAccountPayee");
}

export function isUsableInvoicePayee(
  _account: CashAccount,
  _currency: Currency,
): boolean {
  throw new PortStub(
    "src/lib/cash-accounts/invoice-payee.ts:isUsableInvoicePayee",
  );
}
