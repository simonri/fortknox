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

/** The chart row (types/index.ts BASAccount) as AccountNumber (web_shell.web.02) reads it, until the owner lands. */
export type BASAccount = {
  account_number: string;
  account_name: string;
} & Record<string, unknown>;

/** Stub of useAccounts (ledger.web.01), which AccountNumber (web_shell.web.02) reads. */
export function useAccounts(_activeOnly = true): ReferenceListState & {
  accounts: BASAccount[];
} {
  throw new PortStub("src/lib/reference-data/hooks.ts:useAccounts");
}
