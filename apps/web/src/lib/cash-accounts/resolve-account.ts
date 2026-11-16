import { PortStub } from "@/lib/port-stub";
import type { CashAccount } from "@/types";

/**
 * Stub of Accounted's src/lib/cash-accounts/resolve-account.ts (banking.api.05), which BookDirectlyDialog
 * (integrations_core.web.03) uses to pick the settlement account for the document's currency.
 */
export interface ResolvedAccount {
  account: string;
  fallback: boolean;
}

export function resolveAccount(
  _cashAccounts: CashAccount[],
  _cashAccountId: string | null,
  _currency: string,
): ResolvedAccount {
  throw new PortStub("src/lib/cash-accounts/resolve-account.ts:resolveAccount");
}
