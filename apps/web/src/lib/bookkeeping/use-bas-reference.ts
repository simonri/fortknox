import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/use-bas-reference.ts (ledger.web.01), which AccountNumber
 * (web_shell.web.02) calls; ledger replaces it with the hook that loads the BAS chart chunk.
 */
export function useBasReference(): boolean {
  throw new PortStub(
    "src/lib/bookkeeping/use-bas-reference.ts:useBasReference",
  );
}
