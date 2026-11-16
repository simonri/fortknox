import { PortStub } from "@/lib/port-stub";
import type { EntityType } from "@/types";

/**
 * Stub of Accounted's src/components/bookkeeping/FiscalPeriodDateFields.tsx (bookkeeping.web.04) validateFirstPeriod,
 * which the settings first-period editor (FiscalPeriodEditor, tenancy.web.01) calls; bookkeeping replaces the file
 * with the port. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export interface FiscalPeriodValidation {
  /** User-facing Swedish error, or null if valid */
  error: string | null;
  /** Integer month count, or null if inputs are incomplete/invalid */
  months: number | null;
  /** True if inputs are complete enough to render the summary */
  canSummarise: boolean;
}

export function validateFirstPeriod(
  _startDate: string,
  _endDate: string,
  _entityType: EntityType | undefined,
): FiscalPeriodValidation {
  throw new PortStub(
    "src/components/bookkeeping/FiscalPeriodDateFields.tsx:validateFirstPeriod",
  );
}
