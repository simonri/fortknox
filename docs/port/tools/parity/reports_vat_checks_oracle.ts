/** Oracle for the momsdeklaration's local checks (reports.api.08, record_reports_vat_checks.py). */
import {
  runVatDeclarationChecks,
  selfAssessedVatWithoutAnyInputVat,
  type VatDeclarationCheckContext,
} from "@/lib/reports/vat-declaration-checks";
import type { VatDeclarationRutor } from "@/types";

/** The findings on one declaration; the totals arrive as an object, or null for a caller without them. */
export function vatChecks(
  rutor: VatDeclarationRutor,
  totals: Record<string, { debit: number; credit: number }> | null,
  context: VatDeclarationCheckContext,
) {
  return {
    findings: runVatDeclarationChecks(
      rutor,
      totals ? new Map(Object.entries(totals)) : undefined,
      context,
    ),
    selfAssessed: selfAssessedVatWithoutAnyInputVat(rutor),
  };
}
