// Port of Accounted's src/lib/bokslut/leasing/schemas.ts: the part the browser uses (the create form's starting
// accounts). The request schemas are the API's (api.closing.finance_lease).

/**
 * The accounts a new finansiellt leasingavtal starts from (BAS 2026): 1227
 * Finansiellt leasade inventarier and its 1229, the liability on 2399
 * (BAS has no lease-liability account of its own), payments booked on 5220
 * Hyra av inventarier, interest on 8419, accrued interest on 2960 and the
 * depreciation on 7836 Avskrivningar på leasade tillgångar. The company
 * changes any of them per lease.
 */
export const FINANCE_LEASE_DEFAULT_ACCOUNTS = {
  asset_account: "1227",
  accumulated_depreciation_account: "1229",
  liability_account: "2399",
  lease_cost_account: "5220",
  interest_account: "8419",
  accrued_interest_account: "2960",
  depreciation_account: "7836",
} as const;
