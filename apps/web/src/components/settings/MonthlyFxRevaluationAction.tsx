"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/components/settings/MonthlyFxRevaluationAction.tsx (tenancy.web.08, row
 * in docs/port/manifest/stubs/tenancy.csv): books one month end's currency revaluation (#523). Renders nothing until
 * POST /bookkeeping/currency-revaluation/monthly is served; fxMonthlyRevaluationEnabled is off until then.
 */
export function MonthlyFxRevaluationAction() {
  markPortStub(
    "src/components/settings/MonthlyFxRevaluationAction.tsx:MonthlyFxRevaluationAction",
  );
  return null;
}
