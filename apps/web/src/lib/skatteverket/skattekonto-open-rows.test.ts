import { describe, expect, it } from "vitest";
import {
  isOpenSkattekontoRow,
  isSkattekontoRowBeforeHistory,
  type SkattekontoWorkRow,
} from "./skattekonto-open-rows";

// The browser half of Accounted's skattekonto-open-rows.test.ts; the filter and
// the opening date are tests/skatteverket/test_skattekonto_open_rows.py in the API.
const IB_DATE = "2026-09-01";

const row = (
  overrides: Partial<SkattekontoWorkRow> = {},
): SkattekontoWorkRow => ({
  status: "booked",
  journal_entry_id: null,
  is_ignored: false,
  transaktionsdatum: "2026-10-12",
  ...overrides,
});

describe("which skattekonto rows are open work (crm#2010)", () => {
  it("counts a carried-out, unlinked, unignored row dated on or after the IB", () => {
    expect(isOpenSkattekontoRow(row(), IB_DATE)).toBe(true);
    expect(
      isOpenSkattekontoRow(row({ transaktionsdatum: IB_DATE }), IB_DATE),
    ).toBe(true);
  });

  it("leaves out a row the IB carries: dated before it, listed apart instead", () => {
    const carried = row({ transaktionsdatum: "2026-08-26" });
    expect(isOpenSkattekontoRow(carried, IB_DATE)).toBe(false);
    expect(isSkattekontoRowBeforeHistory(carried, IB_DATE)).toBe(true);
  });

  it("counts every unhandled row when the account has no IB", () => {
    const old = row({ transaktionsdatum: "2025-05-03" });
    expect(isOpenSkattekontoRow(old, null)).toBe(true);
    expect(isSkattekontoRowBeforeHistory(old, null)).toBe(false);
  });

  it("never counts a linked, ignored or upcoming row, before the IB or after it", () => {
    for (const transaktionsdatum of ["2026-08-26", "2026-10-12"]) {
      for (const handled of [
        row({ transaktionsdatum, journal_entry_id: "je-1" }),
        row({ transaktionsdatum, is_ignored: true }),
        row({ transaktionsdatum, status: "upcoming" }),
      ]) {
        expect(isOpenSkattekontoRow(handled, IB_DATE)).toBe(false);
        expect(isSkattekontoRowBeforeHistory(handled, IB_DATE)).toBe(false);
      }
    }
  });
});
