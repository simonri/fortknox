import type { DimensionDto } from "@/components/dimensions/types";
import { markPortStub, PortStub } from "@/lib/port-stub";
import type {
  BookingTemplateLibrary,
  CashAccount,
  FiscalPeriod,
  BASAccount as FullBASAccount,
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

/**
 * The chart row, types/index.ts BASAccount, as Accounted's hooks.ts imports it. It was a loose
 * `{ account_number, account_name } & Record<string, unknown>` until AccountCombobox (bookkeeping.web.03) took the
 * real BASAccount[] its callers hand it from useAccounts.
 */
export type BASAccount = FullBASAccount;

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

/**
 * Stub of useDimensions (ledger.web.01), which the verifikat page (bookkeeping.web.01) calls on every render for the
 * dimension names of tagged lines. Non-throwing: it answers the empty registry the page reads while the real list
 * loads (raw codes render meanwhile). Row: docs/port/manifest/stubs/bookkeeping.csv.
 */
export function useDimensions(): ReferenceListState & {
  dimensions: DimensionDto[];
} {
  markPortStub("src/lib/reference-data/hooks.ts:useDimensions");
  return {
    dimensions: [],
    isLoading: false,
    error: null,
    refresh: async () => undefined,
  };
}

/** Accounted re-exported tenancy's useCompanySettings here (src/components/settings/useSettings.ts). */
export { useCompanySettings } from "@/components/settings/useSettings";
