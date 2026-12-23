import { describe, expect, it } from "vitest";
import { resolveInitialFiscalScope } from "@/lib/reference-data/fiscal-scope";
import type { FiscalPeriod } from "@/types";

/**
 * The year-picker case of src/lib/bookkeeping/__tests__/fiscal-year-law-doors.test.ts
 * (its other doors are services/api/src/api/tests/bookkeeping/test_fiscal_year_law_doors.py):
 * a year has ended only when its last day has passed in Sweden.
 */
const year = (id: string, start: string, end: string) =>
  ({
    id,
    company_id: "company-1",
    name: id,
    period_start: start,
    period_end: end,
    is_closed: false,
    locked_at: null,
    closed_externally: false,
    closing_entry_id: null,
    opening_balances_set: false,
    previous_period_id: null,
  }) as unknown as FiscalPeriod;

describe("a year has ended only when its last day has passed in Sweden", () => {
  const lastDay = "2026-12-31";
  const dayAfter = "2027-01-01";

  it("reads the same in the year picker", () => {
    const scoped = (today: string) =>
      resolveInitialFiscalScope(
        [
          year("fy2026", "2026-01-01", lastDay),
          year("fy2025", "2025-01-01", "2025-12-31"),
        ],
        null,
        { preferLatestEnded: true, includeAllOption: false, today },
      )?.periodId;
    expect(scoped(lastDay)).toBe("fy2025");
    expect(scoped(dayAfter)).toBe("fy2026");
  });
});
