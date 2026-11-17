import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/bas-lazy.ts (ledger.api.07), the lazily loaded BAS chart for client code,
 * which CorrectOpeningBalanceDialog (bookkeeping, ported early by bookkeeping.web.01) reads for the account names of
 * the IB rows; ledger replaces it with the code-split chunk loader. Row: docs/port/manifest/stubs/bookkeeping.csv.
 */

/** bas-reference.ts BASReferenceAccount, the fields the callers read until the owner lands. */
export type BASReferenceAccount = {
  account_number: string;
  account_name: string;
} & Record<string, unknown>;

export function getBasLoadedByNumber(
  _accountNumber: string,
): BASReferenceAccount | undefined {
  throw new PortStub("src/lib/bookkeeping/bas-lazy.ts:getBasLoadedByNumber");
}
