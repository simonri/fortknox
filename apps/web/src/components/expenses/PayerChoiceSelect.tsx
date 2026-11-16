"use client";

import type { PayerChoice } from "@/lib/expenses/payer";
import { PortStub } from "@/lib/port-stub";
import type { AccountingMethod } from "@/types";

export type { ExpensePayer, PayerChoice } from "@/lib/expenses/payer";

/**
 * Stub of Accounted's src/components/expenses/PayerChoiceSelect.tsx (purchasing.web.02), with its props, for the
 * "Vem betalade?" control in the invoice inbox's rail (InvoiceInboxWorkspace, integrations_core.web.04). Rendering it
 * throws until purchasing ports it.
 */
export function PayerChoiceSelect(_props: {
  value: PayerChoice;
  onChange: (next: PayerChoice) => void;
  accountingMethod: AccountingMethod;
  id?: string;
  labelClassName?: string;
  disabled?: boolean;
}): never {
  throw new PortStub(
    "src/components/expenses/PayerChoiceSelect.tsx:PayerChoiceSelect",
  );
}
