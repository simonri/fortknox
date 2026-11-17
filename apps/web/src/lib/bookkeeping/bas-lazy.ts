import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/bas-lazy.ts (ledger.api.07), the lazily loaded BAS chart for client code.
 * CorrectOpeningBalanceDialog (bookkeeping, ported early by bookkeeping.web.01) reads it for the account names of the
 * IB rows, and ChartOfAccountsManager (bookkeeping.web.03) loads the whole catalogue through ensureBasLoaded when the
 * BAS-katalog tab opens; ledger replaces it with the code-split chunk loader. Rows: docs/port/manifest/stubs/bookkeeping.csv.
 */

/** bas-reference.ts BASReferenceAccount, copied as a type until the owner lands. */
export interface BASReferenceAccount {
  account_number: string;
  account_name: string;
  account_class: number;
  account_group: string;
  account_type:
    | "asset"
    | "liability"
    | "equity"
    | "revenue"
    | "expense"
    | "untaxed_reserves";
  normal_balance: "debit" | "credit";
  description: string;
  sru_code: string | null;
  k2_excluded: boolean;
}

export function ensureBasLoaded(): Promise<BASReferenceAccount[]> {
  // Rejects rather than throws, as the async loader would.
  return Promise.reject(
    new PortStub("src/lib/bookkeeping/bas-lazy.ts:ensureBasLoaded"),
  );
}

export function getBasLoadedByNumber(
  _accountNumber: string,
): BASReferenceAccount | undefined {
  throw new PortStub("src/lib/bookkeeping/bas-lazy.ts:getBasLoadedByNumber");
}
