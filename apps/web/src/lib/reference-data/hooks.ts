"use client";

/**
 * Company-scoped reference data, cached for the session.
 *
 * Why: forms and pickers used to fetch the same fiscal periods, accounts,
 * cash accounts, settings, dimensions and templates on every mount and every
 * dialog open (fiscal periods from 47 call sites, settings from 27), each
 * request paying the auth proxy + route wrapper before its own query. That
 * is the customer-visible "fields load late when clicking around". These
 * hooks share one cache entry per company and data set, render from the
 * cache (or the server seed, see components/providers/ReferenceDataSeed.tsx)
 * on first paint, and revalidate in the background.
 *
 * Rules:
 *   - Keys come from lib/reference-data/keys.ts only.
 *   - After a client write, call invalidateReferenceData() from
 *     lib/reference-data/invalidate.ts; the dedupe window is bypassed.
 *   - `revalidateIfStale` stays on so writes made elsewhere (MCP, agent,
 *     another tab, SIE import) surface within a minute of the next mount.
 *   - Consumers needing `entity_type` read useCompany().company.entity_type:
 *     /api/settings falls back to companies.entity_type, this hook does not.
 *
 * Fortknox: TanStack Query in place of SWR. The query key is exactly the
 * `refKeys` key (so invalidate.ts and the seed's `hashKey` address the same
 * entry), SWR's `dedupingInterval` is the entry's `staleTime` (a mount within
 * a minute of the last fetch reads the cache; a later mount refetches in the
 * background, as `revalidateIfStale` did), and `keepPreviousData` keeps the
 * previous key's list on screen while a new key loads. A null key (no active
 * company) never fetches.
 */

import {
  keepPreviousData,
  type QueryKey,
  useQuery,
} from "@tanstack/react-query";
import { useMemo } from "react";
import type { DimensionDto } from "@/components/dimensions/types";
import { useCompanyOptional } from "@/contexts/CompanyContext";
import {
  PINNED_JURISDICTION,
  resolveAccountRole,
} from "@/lib/bookkeeping/account-roles";
import type { CashAccountWithBank } from "@/lib/cash-accounts/labels";
import { paymentBankRow } from "@/lib/cash-accounts/primary";
import { useIsInvoicer } from "@/lib/hooks/use-is-invoicer";
import type {
  Article,
  BASAccount,
  Customer,
  EmployeeMasked,
  FiscalPeriod,
  Supplier,
} from "@/types";
import {
  type BookingTemplateWithUsage,
  fetchAccounts,
  fetchArticles,
  fetchBookingTemplates,
  fetchCashAccounts,
  fetchCustomer,
  fetchCustomers,
  fetchDimensions,
  fetchEmployees,
  fetchFiscalPeriods,
  fetchSuppliers,
  selectAccounts,
} from "./fetchers";
import { isFirstLoadPending } from "./first-load";
import { missingKeepId, withKeptRow } from "./keep-row";
import { refKeys } from "./keys";

export { useCompanySettings } from "@/components/settings/useSettings";

/**
 * Fortknox: the row types other modules' ported code reads through this module while it was a stub (Accounted
 * imported them from types/index.ts, cash-accounts/labels.ts and ./fetchers).
 */
export type { BASAccount, BookingTemplateWithUsage, CashAccountWithBank };

/** Accounted's REFERENCE_SWR_OPTIONS as TanStack Query observer options. */
export const REFERENCE_QUERY_OPTIONS = {
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
  // At most one background refresh per key per minute; invalidation bypasses it.
  staleTime: 60_000,
  // Never blank a picker while a refresh is in flight.
  placeholderData: keepPreviousData,
  // SWR set `error` (and ended `isLoading`) on the first failure and retried
  // behind it; a TanStack retry would hold the query pending instead, so a
  // failed load settles at once and the next mount or invalidation retries.
  retry: false,
} as const;

const EMPTY: never[] = [];

export interface ReferenceListState {
  /** True only while the FIRST load for this key is in flight (no cache, no seed). */
  isLoading: boolean;
  error: unknown;
  /** Re-run the fetch for this key now (bypasses the dedupe window). */
  refresh: () => Promise<unknown>;
}

function useActiveCompanyId(): string | null {
  return useCompanyOptional()?.company?.id ?? null;
}

function useReferenceList<T, K extends readonly unknown[] | null>(
  key: K,
  fetcher: (key: NonNullable<K>) => Promise<T[]>,
): ReferenceListState & { items: T[] } {
  const { data, error, isLoading, refetch } = useQuery<T[]>({
    // A null key is SWR's "do not fetch": the query stays disabled under a key no list uses.
    queryKey: (key ?? ["ref:none"]) as QueryKey,
    queryFn: () => fetcher(key as NonNullable<K>),
    enabled: key !== null,
    ...REFERENCE_QUERY_OPTIONS,
  });
  return {
    items: data ?? (EMPTY as T[]),
    // A seeded key revalidates on mount with the seed already in `data`:
    // that is not a first load (lib/reference-data/first-load.ts).
    isLoading: key !== null && isFirstLoadPending(isLoading, data),
    error: error ?? undefined,
    refresh: refetch,
  };
}

export function useFiscalPeriods(): ReferenceListState & {
  periods: FiscalPeriod[];
} {
  const companyId = useActiveCompanyId();
  const { items, ...state } = useReferenceList(
    refKeys.fiscalPeriods(companyId),
    ([, id]) => fetchFiscalPeriods(id),
  );
  return { periods: items, ...state };
}

export function useCashAccounts(
  options: { enabledOnly?: boolean } = {},
): ReferenceListState & { cashAccounts: CashAccountWithBank[] } {
  const companyId = useActiveCompanyId();
  const { items, ...state } = useReferenceList(
    refKeys.cashAccounts(companyId),
    ([, id]) => fetchCashAccounts(id),
  );
  const enabledOnly = options.enabledOnly ?? false;
  // One cache entry serves both variants: the enabled filter is cheap and
  // keeping a single key means one seed and one invalidation.
  const cashAccounts = useMemo(
    () => (enabledOnly ? items.filter((a) => a.enabled) : items),
    [items, enabledOnly],
  );
  return { cashAccounts, ...state };
}

/**
 * The bank account a dialog starts from when it books a payment with no bank
 * row of its own and nothing else names one: what the server books on
 * (resolvePrimaryBankAccount), the bank role until the accounts have loaded.
 */
export function usePaymentBankLedger(): string {
  const { cashAccounts } = useCashAccounts();
  return (
    paymentBankRow(cashAccounts)?.ledger_account ??
    resolveAccountRole(PINNED_JURISDICTION, "bank")
  );
}

export function useAccounts(
  activeOnly = true,
): ReferenceListState & { accounts: BASAccount[] } {
  const companyId = useActiveCompanyId();
  // The invoicing-only role never reaches the chart of accounts
  // (lib/auth/invoicer-role.ts): no key, so no request the server refuses
  // and the cache then retries without end (for #206). Its pickers get no accounts.
  const invoicer = useIsInvoicer();
  // One cache entry serves both variants, as for cash accounts: a page with
  // an account picker (active) and account labels (all) paid two requests to
  // the same route per load. Inactive rows are under 1% of prod charts.
  const { items, ...state } = useReferenceList(
    invoicer ? null : refKeys.accounts(companyId, false),
    () => fetchAccounts(false),
  );
  const accounts = useMemo(
    () => selectAccounts(items, activeOnly),
    [items, activeOnly],
  );
  return { accounts, ...state };
}

export function useDimensions(): ReferenceListState & {
  dimensions: DimensionDto[];
} {
  const companyId = useActiveCompanyId();
  const { items, ...state } = useReferenceList(
    refKeys.dimensions(companyId),
    () => fetchDimensions(),
  );
  return { dimensions: items, ...state };
}

export function useBookingTemplates(): ReferenceListState & {
  templates: BookingTemplateWithUsage[];
} {
  const companyId = useActiveCompanyId();
  const { items, ...state } = useReferenceList(
    refKeys.bookingTemplates(companyId),
    () => fetchBookingTemplates(),
  );
  return { templates: items, ...state };
}

/**
 * The company's customers. /customers leaves archived customers out, so a
 * form editing a draft, schedule, order or deadline that points at one passes
 * its id as `keepId`: that one customer is fetched on its own and kept in the
 * list (CustomerCombobox's `keepId` then keeps it selectable), or the picker
 * would render blank.
 */
export function useCustomers(
  options: { keepId?: string | null } = {},
): ReferenceListState & { customers: Customer[] } {
  const companyId = useActiveCompanyId();
  const { items, ...state } = useReferenceList(
    refKeys.customers(companyId),
    () => fetchCustomers(),
  );
  const keptId = missingKeepId(items, options.keepId, state.isLoading);
  const keptKey = refKeys.customer(companyId, keptId);
  // No keepPreviousData here: a previous keepId's customer must not linger in
  // the list once the form points elsewhere.
  const { data: kept } = useQuery<Customer | null>({
    queryKey: (keptKey ?? ["ref:none"]) as QueryKey,
    queryFn: () =>
      // A customer that no longer resolves simply leaves the picker unselected.
      fetchCustomer(keptId ?? "").catch(() => null),
    enabled: keptKey !== null,
    refetchOnWindowFocus: REFERENCE_QUERY_OPTIONS.refetchOnWindowFocus,
    refetchOnReconnect: REFERENCE_QUERY_OPTIONS.refetchOnReconnect,
    staleTime: REFERENCE_QUERY_OPTIONS.staleTime,
    retry: REFERENCE_QUERY_OPTIONS.retry,
  });
  const hasKeptKey = keptKey !== null;
  const customers = useMemo(
    () => withKeptRow(items, hasKeptKey ? kept : null),
    [items, hasKeptKey, kept],
  );
  return { customers, ...state };
}

export function useSuppliers(): ReferenceListState & { suppliers: Supplier[] } {
  const companyId = useActiveCompanyId();
  const { items, ...state } = useReferenceList(
    refKeys.suppliers(companyId),
    () => fetchSuppliers(),
  );
  return { suppliers: items, ...state };
}

/**
 * The salary roster, active employees unless `includeInactive`. Invalidate
 * 'ref:employees' after creating, editing or removing an employee.
 */
export function useEmployees(
  options: { includeInactive?: boolean } = {},
): ReferenceListState & { employees: EmployeeMasked[] } {
  const companyId = useActiveCompanyId();
  const includeInactive = options.includeInactive ?? false;
  const { items, ...state } = useReferenceList(
    refKeys.employees(companyId, includeInactive),
    ([, , inactive]) => fetchEmployees(inactive),
  );
  return { employees: items, ...state };
}

export function useArticles(
  options: { includeInactive?: boolean } = {},
): ReferenceListState & { articles: Article[] } {
  const companyId = useActiveCompanyId();
  const includeInactive = options.includeInactive ?? false;
  const { items, ...state } = useReferenceList(
    refKeys.articles(companyId, includeInactive),
    ([, , inactive]) => fetchArticles(inactive),
  );
  return { articles: items, ...state };
}
