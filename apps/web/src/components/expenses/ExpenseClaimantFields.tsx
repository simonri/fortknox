"use client";

import type { ExpensePayer } from "@/lib/expenses/payer";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/expenses/ExpenseClaimantFields.tsx (purchasing.web.02), with its props, for the
 * claimant step of RegisterExpenseDialog (integrations_core.web.04). Rendering it throws until purchasing ports it.
 */
export function ExpenseClaimantFields(_props: {
  payer: ExpensePayer;
  ownerName: string;
  onOwnerNameChange: (name: string) => void;
  employeeId: string;
  onEmployeeChange: (id: string, name: string) => void;
  disabled?: boolean;
  idPrefix?: string;
  className?: string;
  labelClassName?: string;
  inputClassName?: string;
}): never {
  throw new PortStub(
    "src/components/expenses/ExpenseClaimantFields.tsx:ExpenseClaimantFields",
  );
}
