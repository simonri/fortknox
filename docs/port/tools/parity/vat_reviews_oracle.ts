/**
 * Oracle for the parity fixtures of vat.api.02 part 1, recorded by record_vat_filed_periods.py.
 *
 * - reviewFindings: the momsdeklaration's findings on a declaration and a gap list, composed as the web view does (the shared
 *   checks folded with the per-verifikat scan), each with isReviewableVatCheck and vatCheckFingerprint, and
 *   isFilingBlocked. The Python suite reads its findings from here until reports ports the checks.
 * - deferredSale: readDeferredSaleLines, its Map given as an object.
 * - rutorChange: rutorChangeOfLines with the company's own classification given as an object and a list.
 */

import {
  rcInputTotalsFromDeclaration,
  readDeferredSaleLines,
} from "@/lib/reports/vat-declaration";
import { runVatDeclarationChecks } from "@/lib/reports/vat-declaration-checks";
import {
  isFilingBlocked,
  withRcBasisGapFindings,
} from "@/lib/reports/vat-filing-gate";
import {
  isReviewableVatCheck,
  vatCheckFingerprint,
} from "@/lib/vat/check-reviews";
import { rutorChangeOfLines } from "@/lib/vat/voucher-vat-impact";

export function reviewFindings(declaration: any, gaps: any[] | null): unknown {
  const checks = withRcBasisGapFindings(
    runVatDeclarationChecks(
      declaration.rutor,
      rcInputTotalsFromDeclaration(declaration),
      {
        revenueAccountsWithoutRuta: declaration.revenueAccountsWithoutRuta,
        vatAccountsWithoutRuta: declaration.vatAccountsWithoutRuta,
      },
    ),
    gaps === null
      ? { status: "unavailable" }
      : { status: "scanned", gapCount: gaps.length },
    declaration.rcBasisByRate
      ? { rutor: declaration.rutor, rcBasisByRate: declaration.rcBasisByRate }
      : undefined,
  );
  const inputs = { declaration, gaps };
  return {
    checks,
    reviewable: checks.map((check) => isReviewableVatCheck(check, inputs)),
    fingerprints: checks.map((check) => vatCheckFingerprint(check, inputs)),
    blocked: isFilingBlocked(checks),
  };
}

export function deferredSale(
  entryId: string,
  lines: any[],
  shares: Record<string, any[]>,
): unknown {
  return readDeferredSaleLines(entryId, lines, new Map(Object.entries(shares)));
}

export function rutorChange(
  lines: any[],
  own: Record<string, any>,
  explicit: string[],
): unknown {
  return rutorChangeOfLines(lines, {
    mappingByAccount: new Map(Object.entries(own)),
    explicitAccounts: new Set(explicit),
  } as never);
}
