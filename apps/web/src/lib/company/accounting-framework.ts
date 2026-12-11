import type { AccountingFramework } from "@/lib/analytics/properties";

/**
 * The browser half of Accounted's src/lib/company/accounting-framework.ts (tenancy.api.05's row; the server half is
 * api.companies.accounting_framework): what the K2/K3 settings form reads from GET /company/accounting-framework,
 * copied by tenancy.delta.03.
 */

export type AccountingFrameworkSource =
  | "company_default"
  | "annual_report"
  | "previous_year"
  | "election"
  | "company_fallback";

/**
 * Whether a stored framework can be relied on as the one the year's
 * årsredovisning was prepared under. A company default (or the fallback)
 * cannot: the K3 to K2 switch and the first-K3-year check ask the user then.
 */
export function isReliableFrameworkSource(
  source: AccountingFrameworkSource | null | undefined,
): boolean {
  return (
    source === "election" ||
    source === "annual_report" ||
    source === "previous_year"
  );
}

export interface FiscalYearRef {
  id: string;
  name: string;
  period_start: string;
  period_end: string;
  is_closed: boolean;
  locked_at: string | null;
}

export interface FiscalYearFramework extends FiscalYearRef {
  framework: AccountingFramework;
  source: AccountingFrameworkSource;
  change_reason: string | null;
}
