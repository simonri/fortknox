"use client";

import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@fortknox/ui/components/card";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { CHART_TOOLTIP_PROPS } from "@/components/reports/chart-tooltip";
import { formatCurrency } from "@/lib/utils";

export interface MonthlyDataPoint {
  label: string;
  income: number;
  expenses: number;
}

interface IncomeExpenseChartProps {
  months: MonthlyDataPoint[];
}

export function IncomeExpenseChart({ months }: IncomeExpenseChartProps) {
  if (months.length === 0) return null;

  return (
    <Card className="mb-4">
      <CardHeader>
        <CardTitle className="text-base">
          Intäkter vs Kostnader per månad
        </CardTitle>
      </CardHeader>
      <CardContent>
        <ResponsiveContainer width="100%" height={300}>
          <BarChart
            data={months}
            margin={{ top: 5, right: 30, left: 20, bottom: 5 }}
          >
            <CartesianGrid strokeDasharray="3 3" vertical={false} />
            <XAxis dataKey="label" tick={{ fontSize: 12 }} />
            <YAxis
              tickFormatter={(v) =>
                new Intl.NumberFormat("sv-SE", { notation: "compact" }).format(
                  v,
                )
              }
            />
            <Tooltip
              {...CHART_TOOLTIP_PROPS}
              formatter={(value, name) => [
                formatCurrency(Number(value)),
                name === "income" ? "Intäkter" : "Kostnader",
              ]}
            />
            <Legend
              verticalAlign="top"
              align="right"
              iconType="square"
              iconSize={10}
              wrapperStyle={{ fontSize: 12, paddingBottom: 8 }}
              formatter={(value) =>
                value === "income" ? "Intäkter" : "Kostnader"
              }
            />
            <Bar
              dataKey="income"
              fill="hsl(var(--chart-1))"
              radius={[4, 4, 0, 0]}
            />
            <Bar
              dataKey="expenses"
              fill="hsl(var(--chart-2))"
              radius={[4, 4, 0, 0]}
            />
          </BarChart>
        </ResponsiveContainer>
      </CardContent>
    </Card>
  );
}
