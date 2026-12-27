/**
 * Oracle for closing.api.15 (part 1): the schedule of a finansiellt leasingavtal, its years and their verifikat lines, and the
 * voucher of the transition to K3 with the deferred tax it opens with. Recorded by
 * docs/port/tools/parity/record_closing_api15_leasing_transition.py.
 */

import {
  adjustmentErrors,
  K3_RELIEF_RULES,
  type TransitionAdjustment,
  transitionLines,
} from "@/lib/bokslut/k3-transition/transition";
import {
  accruedInterestAt,
  type FinanceLease,
  initialRecognitionLines,
  leaseSchedule,
  leaseYear,
  yearEndLines,
} from "@/lib/bokslut/leasing/finance-lease";
import {
  closingDeferredTax,
  type DeferredTaxBalances,
  deferredTaxPosting,
  type TemporaryDifferenceInput,
} from "@/lib/bokslut/tax-provision/deferred-tax";
import {
  type DeferredTaxAssessment,
  deferredTaxItems,
} from "@/lib/bokslut/tax-provision/deferred-tax-service";

const ACCOUNTS = {
  asset: "1227",
  accumulatedDepreciation: "1229",
  liability: "2399",
  accruedInterest: "2960",
  leaseCost: "5220",
  interest: "8419",
  depreciation: "7836",
};

export function financeLease(
  lease: FinanceLease,
  periods: Array<{ period_start: string; period_end: string }>,
) {
  const { ratePerPeriod, ...schedule } = leaseSchedule(lease);
  const full = { ...schedule, ratePerPeriod };
  return {
    schedule,
    // Math.pow's last digits differ between V8 and libm.
    rate: Math.round(ratePerPeriod * 1e10),
    start: initialRecognitionLines(lease, full, ACCOUNTS, "6550"),
    years: periods.map(({ period_start, period_end }) => {
      const year = leaseYear(lease, full, period_start, period_end);
      const opening = accruedInterestAt(lease, full, period_start);
      return {
        year,
        opening,
        lines: yearEndLines(lease, year, ACCOUNTS, opening),
      };
    }),
  };
}

export function transitionVoucher(
  assessment: DeferredTaxAssessment,
  deficit: number,
  computed: TemporaryDifferenceInput[],
  balances: DeferredTaxBalances,
  adjustments: TransitionAdjustment[],
) {
  const items = deferredTaxItems(assessment, deficit, undefined, computed);
  const posting = deferredTaxPosting(balances, closingDeferredTax(items));
  return {
    items,
    posting,
    errors: adjustmentErrors(adjustments),
    lines: transitionLines({
      equityAccount: "2091",
      adjustments,
      deferredTaxLines: posting.lines,
    }),
  };
}

export function reliefRules() {
  return K3_RELIEF_RULES;
}
