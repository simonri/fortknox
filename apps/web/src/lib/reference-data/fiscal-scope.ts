import { PortStub } from "@/lib/port-stub";

/**
 * Stubs of Accounted's src/lib/reference-data/fiscal-scope.ts (ledger.api.08), which the fiscal-year pickers
 * (web_shell.web.01) call; ledger replaces them with the port. FiscalPeriod is the subset of types/index.ts's row the
 * pickers read, until the shared web types land with the owner.
 */

export interface FiscalPeriod {
  id: string;
  company_id?: string;
  name: string;
  period_start: string;
  period_end: string;
  is_closed: boolean;
  locked_at: string | null;
}

export interface FiscalScopeOptions {
  includeAllOption: boolean;
  preferLatestEnded?: boolean;
  today?: string;
}

export interface FiscalScopePick {
  periodId: string | null;
  period: FiscalPeriod | null;
}

/** The periods newest first, without those not yet started when `hideFuturePeriods`. */
export function prepareFiscalPeriods(
  _periods: readonly FiscalPeriod[],
  _hideFuturePeriods: boolean,
  _today?: string,
): FiscalPeriod[] {
  throw new PortStub(
    "src/lib/reference-data/fiscal-scope.ts:prepareFiscalPeriods",
  );
}

/** What a picker selects on load (the persisted choice, else the newest started period), or null. */
export function resolveInitialFiscalScope(
  _periods: readonly FiscalPeriod[],
  _stored: string | null,
  _options: FiscalScopeOptions,
): FiscalScopePick | null {
  throw new PortStub(
    "src/lib/reference-data/fiscal-scope.ts:resolveInitialFiscalScope",
  );
}
