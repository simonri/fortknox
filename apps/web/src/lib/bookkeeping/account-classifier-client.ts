import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/account-classifier-client.ts (ledger.api.01), the client-side account
 * classification AddAccountDialog (bookkeeping, ported early by bookkeeping.web.01) derives the type and normal
 * balance from; ledger replaces it (with account-classifier-heuristic.ts). Row: docs/port/manifest/stubs/bookkeeping.csv.
 */

/** account-classifier-heuristic.ts ClassifiedAccount. */
export interface ClassifiedAccount {
  account_type:
    | "asset"
    | "liability"
    | "equity"
    | "revenue"
    | "expense"
    | "untaxed_reserves";
  normal_balance: "debit" | "credit";
}

export function classifyAccountClient(
  _accountNumber: string,
): ClassifiedAccount {
  throw new PortStub(
    "src/lib/bookkeeping/account-classifier-client.ts:classifyAccountClient",
  );
}
