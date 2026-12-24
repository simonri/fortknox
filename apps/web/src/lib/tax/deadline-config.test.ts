/** The AGI payment day the salary run page names, against Accounted's getAgiPaymentDueDate at f55bc8614. */
import { describe, expect, it } from "vitest";
import { getAgiPaymentDueDate } from "./deadline-config";

const SMALL = { vat_registered: true, vat_taxable_base_over_40m: false };
const LARGE = { vat_registered: true, vat_taxable_base_over_40m: true };

describe("getAgiPaymentDueDate", () => {
  it.each([
    ["the 12th of the month after", 2026, 1, SMALL, "2026-02-12"],
    ["the 17th in August", 2026, 7, SMALL, "2026-08-17"],
    ["the 12th in August above SEK 40M", 2026, 7, LARGE, "2026-08-12"],
    ["the 17th in January, moved off a Sunday", 2026, 12, SMALL, "2027-01-18"],
    ["the 17th in January above SEK 40M too", 2025, 12, LARGE, "2026-01-19"],
    ["the banking day after a Sunday", 2026, 3, SMALL, "2026-04-13"],
  ] as const)("is %s", (_what, year, month, settings, expected) => {
    expect(getAgiPaymentDueDate(year, month, settings)).toBe(expected);
  });

  it("is null for a month that does not exist", () => {
    expect(getAgiPaymentDueDate(2026, 13, SMALL)).toBeNull();
  });
});
