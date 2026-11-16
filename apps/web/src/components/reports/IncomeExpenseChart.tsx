import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/reports/IncomeExpenseChart.tsx (reports.web.03), which the byrå Nyckeltal view
 * (ByraKpiView, tenancy.web.01) renders: renders nothing until the owner ports the recharts chart. Its data shape is
 * copied as the TS spells it. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export interface MonthlyDataPoint {
  label: string;
  income: number;
  expenses: number;
}

interface IncomeExpenseChartProps {
  months: MonthlyDataPoint[];
}

export function IncomeExpenseChart(_props: IncomeExpenseChartProps) {
  markPortStub(
    "src/components/reports/IncomeExpenseChart.tsx:IncomeExpenseChart",
  );
  return null;
}
