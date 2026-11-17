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
import type { CashAccountWithBank } from "@/lib/cash-accounts/labels";
import type {
  Article,
  BASAccount,
  Customer,
  FiscalPeriod,
  Supplier,
} from "@/types";
import {
  type BookingTemplateWithUsage,
  fetchAccounts,
  fetchArticles,
  fetchBookingTemplates,
  fetchCashAccounts,
  fetchCustomers,
  fetchDimensions,
  fetchFiscalPeriods,
  fetchSuppliers,
} from "./fetchers";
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
    isLoading: key !== null && isLoading,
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

export function useAccounts(
  activeOnly = true,
): ReferenceListState & { accounts: BASAccount[] } {
  const companyId = useActiveCompanyId();
  const { items, ...state } = useReferenceList(
    refKeys.accounts(companyId, activeOnly),
    ([, , active]) => fetchAccounts(active),
  );
  return { accounts: items, ...state };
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

export function useCustomers(): ReferenceListState & { customers: Customer[] } {
  const companyId = useActiveCompanyId();
  const { items, ...state } = useReferenceList(
    refKeys.customers(companyId),
    () => fetchCustomers(),
  );
  return { customers: items, ...state };
}

export function useSuppliers(): ReferenceListState & { suppliers: Supplier[] } {
  const companyId = useActiveCompanyId();
  const { items, ...state } = useReferenceList(
    refKeys.suppliers(companyId),
    () => fetchSuppliers(),
  );
  return { suppliers: items, ...state };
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
