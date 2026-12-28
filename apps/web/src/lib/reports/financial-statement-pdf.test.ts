import { describe, expect, it } from "vitest";
import type { IncomeStatementReport, IncomeStatementSection } from "@/types";
import { incomeStatementLayout } from "./financial-statement-pdf";

function section(
  title: string,
  account: string,
  amount: number,
): IncomeStatementSection {
  return {
    title,
    rows: [{ account_number: account, account_name: title, amount }],
    subtotal: amount,
  };
}

function report(
  financial: IncomeStatementSection[],
  netResult: number,
): IncomeStatementReport {
  return {
    revenue_sections: [section("Huvudintäkter", "3001", 500_000)],
    total_revenue: 500_000,
    expense_sections: [section("Lokalkostnader", "5010", 120_000)],
    total_expenses: 120_000,
    financial_sections: financial,
    total_financial: financial.reduce((sum, s) => sum + s.subtotal, 0),
    net_result: netResult,
    period: { start: "2026-01-01", end: "2026-12-31" },
  };
}

describe("incomeStatementLayout", () => {
  it("places Resultat efter finansiella poster after the blocks above it, other class-8 groups included", () => {
    const layout = incomeStatementLayout(
      report(
        [
          section("Räntekostnader", "8410", -3_000),
          section("Övriga finansiella poster", "8510", 500),
          section("Bokslutsdispositioner", "8811", -50_000),
        ],
        327_500,
      ),
    );

    expect(layout.operatingResult).toBe(380_000);
    expect(layout.class8.map((b) => [b.group.key, b.total])).toEqual([
      ["finansiella_poster", -3_000],
      ["ovriga_finansiella_poster", 500],
      ["bokslutsdispositioner", -50_000],
    ]);
    expect(layout.resultAfterFinancial).toBe(377_500);
  });

  it("has no Resultat efter finansiella poster when class 8 holds only bokslutsdispositioner and skatt", () => {
    const layout = incomeStatementLayout(
      report([section("Skatter och årets resultat", "8910", -68_000)], 312_000),
    );

    expect(layout.class8.map((b) => b.group.key)).toEqual(["skatter"]);
    expect(layout.resultAfterFinancial).toBeNull();
  });
});
