import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";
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

/** Accounted's EffectiveScopeOptions (src/lib/reference-data/fiscal-scope.ts). */
interface EffectiveScopeOptions {
  allowAll?: boolean;
  hideFuture?: boolean;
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
 * Non-throwing stub of useFiscalScope (bookkeeping.delta.01, the årsredovisning page calls it on every render): no
 * app-wide year is chosen and the scope never reads as ready, so a page holds its first fetch as it does while the
 * periods load.
 */
export function useFiscalScope(
  _options: EffectiveScopeOptions = {},
): FiscalScope {
  markPortStub(
    "src/components/providers/FiscalScopeProvider.tsx:useFiscalScope",
  );
  return {
    periodId: null,
    period: null,
    periods: [],
    ready: false,
    setPeriodId: () => {},
  };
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
