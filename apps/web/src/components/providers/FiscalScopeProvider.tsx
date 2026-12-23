import { type ReactNode, useMemo } from "react";
import { STORAGE_KEY_PREFIX } from "@/components/common/fiscal-year-storage";
import { useCompanyOptional } from "@/contexts/CompanyContext";
import { markPortStub } from "@/lib/port-stub";
import {
  type EffectiveScopeOptions,
  effectiveFiscalScope,
  prepareFiscalPeriods,
  resolveAppFiscalChoice,
} from "@/lib/reference-data/fiscal-scope";
import { useFiscalPeriods } from "@/lib/reference-data/hooks";
import type { FiscalPeriod } from "@/types";

/**
 * Stub of Accounted's src/components/providers/FiscalScopeProvider.tsx (import_export.web.06), mounted by every
 * dashboard shell (web_shell.delta.01): renders its children until the owner ports it.
 */
export function FiscalScopeProvider({ children }: { children: ReactNode }) {
  markPortStub(
    "src/components/providers/FiscalScopeProvider.tsx:FiscalScopeProvider",
  );
  return <>{children}</>;
}

export interface FiscalScope {
  /** The period this page shows, or null for all years (only where allowAll). */
  periodId: string | null;
  period: FiscalPeriod | null;
  /** Every period, newest first, for a page that lists them. */
  periods: FiscalPeriod[];
  /** False until the periods have loaded and the choice is restored: hold the first fetch. */
  ready: boolean;
  /** Change the app-wide year (the sidebar does; a page rarely needs to). */
  setPeriodId: (periodId: string | null) => void;
}

/**
 * Behaving stub of the same file's useFiscalScope (import_export.web.06), needed by reconciliation.delta.01: the year
 * this company last chose (the persisted app-wide choice, else the newest started one) under the page's constraints.
 * Without the provider's state the setter does nothing, and a choice made while the page is open is not followed.
 */
export function useFiscalScope(
  options: EffectiveScopeOptions = {},
): FiscalScope {
  markPortStub(
    "src/components/providers/FiscalScopeProvider.tsx:useFiscalScope",
  );
  const companyId = useCompanyOptional()?.company?.id ?? null;
  const { periods: cached, isLoading } = useFiscalPeriods();
  const { allowAll, hideFuture } = options;
  const ready = companyId !== null && !isLoading;
  const periods = useMemo(() => prepareFiscalPeriods(cached, false), [cached]);
  const pick = useMemo(() => {
    let stored: string | null = null;
    try {
      stored = companyId
        ? window.localStorage.getItem(STORAGE_KEY_PREFIX + companyId)
        : null;
    } catch {
      // Storage blocked (private mode, a sandboxed frame): the default year.
    }
    return effectiveFiscalScope(
      periods,
      ready ? resolveAppFiscalChoice(periods, stored) : null,
      { allowAll, hideFuture },
    );
  }, [companyId, periods, ready, allowAll, hideFuture]);
  return { ...pick, periods, ready, setPeriodId: () => {} };
}

/**
 * Non-throwing stub of useUrlFiscalPeriod (bookkeeping.delta.01, the årsredovisning page calls it on every render):
 * the URL's period id, which the page fetches, without syncing it with the sidebar year.
 */
export function useUrlFiscalPeriod(
  urlPeriodId: string | null,
  _basePath: string,
  _options: EffectiveScopeOptions = {},
): string | null {
  markPortStub(
    "src/components/providers/FiscalScopeProvider.tsx:useUrlFiscalPeriod",
  );
  return urlPeriodId;
}
