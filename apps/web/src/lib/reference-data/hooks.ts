import { PortStub } from "@/lib/port-stub";
import type {
  BookingTemplateLibrary,
  CashAccount,
  FiscalPeriod,
} from "@/types";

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

/** cash-accounts/labels.ts CashAccountWithBank, as the settings cash-account forms read it. */
export type CashAccountWithBank = CashAccount & {
  bank_connection: {
    bank_name: string | null;
    status?: string | null;
  } | null;
};

/** Stub of useCashAccounts (ledger.web.01), which the settings cash-account forms (tenancy.web.01) read. */
export function useCashAccounts(
  _options: { enabledOnly?: boolean } = {},
): ReferenceListState & { cashAccounts: CashAccountWithBank[] } {
  throw new PortStub("src/lib/reference-data/hooks.ts:useCashAccounts");
}

/** fetchers.ts BookingTemplateWithUsage. */
export type BookingTemplateWithUsage = BookingTemplateLibrary & {
  last_used_at: string | null;
  is_hidden: boolean;
};

/** Stub of useBookingTemplates (ledger.web.01), which the settings booking templates panel (tenancy.web.01) reads. */
export function useBookingTemplates(): ReferenceListState & {
  templates: BookingTemplateWithUsage[];
} {
  throw new PortStub("src/lib/reference-data/hooks.ts:useBookingTemplates");
}

/** Accounted re-exported tenancy's useCompanySettings here (src/components/settings/useSettings.ts). */
export { useCompanySettings } from "@/components/settings/useSettings";
