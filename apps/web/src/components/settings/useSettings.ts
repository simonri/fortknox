"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  createContext,
  createElement,
  type ReactNode,
  useCallback,
  useContext,
} from "react";
import { useCompany } from "@/contexts/CompanyContext";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { CompanySettings } from "@/types";

/** A company_settings row (Accounted's types/index.ts CompanySettings). */
export type { CompanySettings };

export interface SettingsState {
  settings: CompanySettings | null;
  /** True while the fetch for the active company is in flight. */
  isLoading: boolean;
  /** True once a fetch finished without a row (or errored): distinct from loading. */
  error: boolean;
  /**
   * True when the read itself failed and no row is on screen: a failed load
   * to retry, not a company without settings (which `error` alone cannot tell).
   */
  loadFailed: boolean;
  updateSettings: (updates: Partial<CompanySettings>) => void;
  refetch: () => Promise<void>;
}

/** The shared cache key of one company's settings row (Accounted's SWR key). */
export function companySettingsQueryKey(companyId: string) {
  return ["company_settings", companyId] as const;
}

/**
 * GET /settings: the active company's company_settings row. A missing row answers 500 (`.single()` on zero rows),
 * which settles as `error` exactly like the SWR fetcher's `maybeSingle()` null did.
 */
async function fetchCompanySettings(): Promise<CompanySettings | null> {
  const res = await apiFetch("/settings", { cache: "no-store" });
  if (!res.ok) throw new Error(`GET /settings failed: ${res.status}`);
  const json = (await res.json()) as { data?: CompanySettings | null };
  return json.data ?? null;
}

/**
 * Standalone settings fetcher: loads `company_settings` for the active company
 * (resolved from CompanyContext). Use this OUTSIDE the settings surface (e.g. the
 * reports VAT view). Inside the settings surface, read the shared instance with
 * `useSettings()` instead: `SettingsProvider` mounts exactly one of these so
 * switching sections reuses the loaded data rather than refetching.
 *
 * Fortknox: TanStack Query in place of SWR (the same shared, deduped cache entry per company), and the API's
 * GET /settings in place of the Supabase table read; the API resolves the same active company.
 */
export function useCompanySettings(): SettingsState {
  const { company } = useCompany();
  const companyId = company?.id ?? null;
  const queryClient = useQueryClient();

  // Disabled without an active company (the no-company escape hatch): a settled empty state, never a spinner.
  const {
    data,
    error: queryError,
    isLoading,
    refetch: refetchQuery,
  } = useQuery({
    queryKey: companySettingsQueryKey(companyId ?? ""),
    queryFn: fetchCompanySettings,
    enabled: companyId !== null,
    retry: false,
  });

  const updateSettings = useCallback(
    (updates: Partial<CompanySettings>) => {
      if (!companyId) return;
      // Optimistic local patch only: callers persist through their own API
      // routes. No refetch, so the patch isn't immediately overwritten by a
      // refetch racing the server-side write.
      queryClient.setQueryData<CompanySettings | null>(
        companySettingsQueryKey(companyId),
        (prev) => (prev ? { ...prev, ...updates } : prev),
      );
    },
    [companyId, queryClient],
  );

  const refetch = useCallback(async () => {
    await refetchQuery();
  }, [refetchQuery]);

  // Accounted's isFirstLoadPending (lib/reference-data/first-load.ts): a fetch in flight with nothing to show yet.
  // TanStack Query's isLoading already is exactly that (pending without data, fetching), seeded or not.
  const firstLoadPending = companyId ? isLoading : false;

  return {
    settings: data ?? null,
    isLoading: firstLoadPending,
    // Same contract as before SWR: error means "settled without a row"
    // (query failure or missing company_settings row), never mid-flight.
    error: companyId
      ? !firstLoadPending && (Boolean(queryError) || !data)
      : false,
    loadFailed: companyId
      ? !firstLoadPending && Boolean(queryError) && !data
      : false,
    updateSettings,
    refetch,
  };
}

const SettingsContext = createContext<SettingsState | null>(null);

/**
 * Hosts one shared settings fetch for the whole settings surface. Mounted once by
 * `SettingsShell`, it survives section swaps (the shell re-renders rather than
 * remounting when the active section changes), so moving between settings tabs
 * reuses the loaded data instead of refetching and re-flashing the skeleton.
 */
export function SettingsProvider({ children }: { children: ReactNode }) {
  const value = useCompanySettings();
  return createElement(SettingsContext.Provider, { value }, children);
}

/**
 * Read the shared settings instance. Must be rendered within a `SettingsProvider`
 * (every settings section is, via `SettingsShell`). Outside the settings surface,
 * use `useCompanySettings()` instead.
 */
export function useSettings(): SettingsState {
  const ctx = useContext(SettingsContext);
  if (!ctx) {
    throw new Error("useSettings must be used within a SettingsProvider");
  }
  return ctx;
}
