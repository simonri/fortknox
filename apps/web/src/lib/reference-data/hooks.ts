import { PortStub } from "@/lib/port-stub";
import type { FiscalPeriod } from "@/lib/reference-data/fiscal-scope";

/**
 * Stub of Accounted's src/lib/reference-data/hooks.ts useFiscalPeriods (ledger.web.01), which the fiscal-year pickers
 * (web_shell.web.01) read; ledger replaces it with the session-cached reference list.
 */

export interface ReferenceListState {
  isLoading: boolean;
  error: unknown;
  refresh: () => Promise<unknown>;
}

export function useFiscalPeriods(): ReferenceListState & {
  periods: FiscalPeriod[];
} {
  throw new PortStub("src/lib/reference-data/hooks.ts:useFiscalPeriods");
}
