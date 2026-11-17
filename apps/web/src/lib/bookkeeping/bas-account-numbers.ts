import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/bas-account-numbers.ts (ledger.api.01), which AddAccountDialog (bookkeeping,
 * ported early by bookkeeping.web.01) calls to warn about a standard BAS number; ledger replaces it with the list.
 * Row: docs/port/manifest/stubs/bookkeeping.csv.
 */
export function isStandardBASAccountNumber(_accountNumber: string): boolean {
  throw new PortStub(
    "src/lib/bookkeeping/bas-account-numbers.ts:isStandardBASAccountNumber",
  );
}
