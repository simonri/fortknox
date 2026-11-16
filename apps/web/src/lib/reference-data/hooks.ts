import { PortStub } from "@/lib/port-stub";
import type { FiscalPeriod } from "@/lib/reference-data/fiscal-scope";
import type { CashAccount } from "@/types";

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

/**
 * Stub of useCashAccounts (ledger.web.01), which BookDirectlyDialog (integrations_core.web.03) reads for the
 * settlement account. CashAccountWithBank (src/lib/cash-accounts/labels.ts) adds the bank connection's name.
 */
export type CashAccountWithBank = CashAccount & {
  bank_connection: { bank_name: string | null; status?: string | null } | null;
};

export function useCashAccounts(
  _options: { enabledOnly?: boolean } = {},
): ReferenceListState & { cashAccounts: CashAccountWithBank[] } {
  throw new PortStub("src/lib/reference-data/hooks.ts:useCashAccounts");
}

/** Accounted re-exported tenancy's useCompanySettings here (src/components/settings/useSettings.ts, a stub). */
export { useCompanySettings } from "@/components/settings/useSettings";
