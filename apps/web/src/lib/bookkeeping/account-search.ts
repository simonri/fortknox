import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/account-search.ts foldText (ledger.api.01), which correction-line-account
 * (bookkeeping.api.04) compares a line description with the previous account's name through. Ledger replaces it with
 * the port. Row: docs/port/manifest/stubs/bookkeeping.csv.
 */
export function foldText(_input: string): string {
  throw new PortStub("src/lib/bookkeeping/account-search.ts:foldText");
}
