import { describe, expect, it } from "vitest";
import { resolvePreset } from "@/lib/reports/report-range-preset";

// resolvePreset of Accounted's src/components/common/ReportDateRange.tsx (no Accounted test covers it).
describe("resolvePreset", () => {
  const start = "2025-01-01";
  const end = "2025-12-31";

  it("leaves the range open for the full year and custom", () => {
    expect(resolvePreset("full_year", start, end, "2025-06-15")).toEqual({});
    expect(resolvePreset("custom", start, end, "2025-06-15")).toEqual({});
  });

  it("runs YTD from the period start to the reference date, clamped to the period", () => {
    expect(resolvePreset("ytd", start, end, "2025-06-15")).toEqual({
      fromDate: start,
      toDate: "2025-06-15",
    });
    expect(resolvePreset("ytd", start, end, "2026-02-01")).toEqual({
      fromDate: start,
      toDate: end,
    });
  });

  it("resolves the calendar month, the previous month and the quarter", () => {
    expect(resolvePreset("this_month", start, end, "2025-02-10")).toEqual({
      fromDate: "2025-02-01",
      toDate: "2025-02-28",
    });
    expect(resolvePreset("last_month", start, end, "2025-03-10")).toEqual({
      fromDate: "2025-02-01",
      toDate: "2025-02-28",
    });
    expect(resolvePreset("this_quarter", start, end, "2025-08-20")).toEqual({
      fromDate: "2025-07-01",
      toDate: "2025-09-30",
    });
  });

  it("collapses a month outside the period to the nearest boundary", () => {
    expect(resolvePreset("last_month", start, end, "2025-01-10")).toEqual({
      fromDate: start,
      toDate: start,
    });
  });
});
