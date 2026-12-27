/** Oracle for the momsdeklaration's local checks and its filing gate (reports.api.08, record_reports_vat_checks.py). */
import { vatClearingAccounts } from "@/lib/reports/vat-declaration";
import {
  runVatDeclarationChecks,
  selfAssessedVatWithoutAnyInputVat,
  type VatDeclarationCheckContext,
} from "@/lib/reports/vat-declaration-checks";
import {
  isFilingBlocked,
  rcBasisTotalsByRate,
  withRcBasisGapFindings,
  type RcBasisGapScan,
} from "@/lib/reports/vat-filing-gate";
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

/** What the gate says of one declaration: its checks, the scan per verifikat, and the basis per momssats of the totals. */
export function vatGate(
  rutor: VatDeclarationRutor,
  totals: Record<string, { debit: number; credit: number }>,
  own: { explicit: string[]; rates: Record<string, number>; boxes: string[] },
  scan: RcBasisGapScan,
  withEvidence: boolean,
) {
  const rcBasisByRate = rcBasisTotalsByRate(new Map(Object.entries(totals)), {
    explicitAccounts: new Set(own.explicit),
    rcBasisRateByAccount: new Map(Object.entries(own.rates)),
  });
  const findings = withRcBasisGapFindings(
    runVatDeclarationChecks(rutor),
    scan,
    withEvidence ? { rutor, rcBasisByRate } : undefined,
  );
  const mapping = { box: "ruta30", side: "credit" } as const;
  return {
    rcBasisByRate,
    findings,
    blocked: isFilingBlocked(findings),
    clearing: vatClearingAccounts({
      mappingByAccount: new Map(own.boxes.map((account) => [account, mapping])),
    }),
  };
}
