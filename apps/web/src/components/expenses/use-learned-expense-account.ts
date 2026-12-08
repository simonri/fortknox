"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of useLearnedExpenseAccount from Accounted's src/components/expenses/use-learned-expense-account.ts
 * (purchasing.web.05), with its signature. The real hook reads the counterparty template and the company's claims
 * and asks lib/expenses/learned-account.ts which cost account this merchant was booked on before; purchasing has
 * not ported that rule. Its own "nothing learned" answer is null, so the stub answers null (the field stays for the
 * person to pick) and marks itself; purchasing replaces this file with the port.
 */
export interface LearnedExpenseAccount {
  account: string;
}

export function useLearnedExpenseAccount(
  _merchant: string | null,
  _chart: ReadonlySet<string>,
): LearnedExpenseAccount | null {
  markPortStub(
    "src/components/expenses/use-learned-expense-account.ts:useLearnedExpenseAccount",
  );
  return null;
}
