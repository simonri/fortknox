/** Oracle for the monthly breakdown and the KPI report's trial balance rows (reports.api.06, record_reports_kpi.py). */

import {
  buildOpeningBalances,
  buildTrialBalanceRows,
} from "@/lib/reports/kpi-aggregates";
import { assembleMonthlyBreakdown } from "@/lib/reports/monthly-breakdown";

type Row = Record<string, any>;

export const months = (start: string, end: string, buckets: Row[]) =>
  assembleMonthlyBreakdown(start, end, buckets as never);

export const balanceRows = (
  ob: Row[],
  prior: Row[] | null,
  period: Row[],
  chart: Row[],
) =>
  buildTrialBalanceRows(
    buildOpeningBalances({ ob } as never, prior as never),
    period as never,
    new Map(
      chart.map((a) => [a.account_number, { name: a.name, class: a.class }]),
    ),
  );
