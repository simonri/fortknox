import { PortStub } from "@/lib/port-stub";
import type { FiscalPeriod } from "@/types";

/**
 * Stub of Accounted's src/lib/bookkeeping/suggest-fiscal-period.ts (bookkeeping.api.07) suggestSeedDate,
 * fiscalYearName and isDerivedFiscalYearName, which the settings fiscal-years manager and its edit dialog
 * (FiscalYearsManager, FiscalYearEditDialog, tenancy.web.01) call;
 * bookkeeping replaces them with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

type PeriodRange = Pick<FiscalPeriod, "period_start" | "period_end">;

export function suggestSeedDate(
  _periods: PeriodRange[],
  _today: string,
): string {
  throw new PortStub(
    "src/lib/bookkeeping/suggest-fiscal-period.ts:suggestSeedDate",
  );
}

export function fiscalYearName(_start: string, _end: string): string {
  throw new PortStub(
    "src/lib/bookkeeping/suggest-fiscal-period.ts:fiscalYearName",
  );
}

export function isDerivedFiscalYearName(_name: string): boolean {
  throw new PortStub(
    "src/lib/bookkeeping/suggest-fiscal-period.ts:isDerivedFiscalYearName",
  );
}
