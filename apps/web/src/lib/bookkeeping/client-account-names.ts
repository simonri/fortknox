import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/client-account-names.ts (ledger.api.07), which AccountChip
 * (web_shell.web.02) reads; ledger replaces it with the port.
 */
export function getAccountName(_accountNumber: string): string {
  throw new PortStub(
    "src/lib/bookkeeping/client-account-names.ts:getAccountName",
  );
}

/** Stub of formatAccountWithName (ledger.api.07), which the settings counterparty templates panel (tenancy.web.01)
 *  renders account numbers with. */
export function formatAccountWithName(_accountNumber: string): string {
  throw new PortStub(
    "src/lib/bookkeeping/client-account-names.ts:formatAccountWithName",
  );
}
