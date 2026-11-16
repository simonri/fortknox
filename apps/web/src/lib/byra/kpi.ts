/**
 * The browser half of Accounted's src/lib/byra/kpi-aggregate.ts and kpi-overview.ts (the server half is
 * api.teams.kpi): the period presets the Nyckeltal picker offers and the overview shape GET /byra/kpi answers.
 */

import type { MonthlyDataPoint } from "@/components/reports/IncomeExpenseChart";
import type { ClientDeadline, ClientOverview } from "@/lib/clients/aggregate";

export type KpiPeriodPreset = "month" | "quarter" | "ytd" | "12m";

export const KPI_PERIOD_PRESETS: KpiPeriodPreset[] = [
  "month",
  "quarter",
  "ytd",
  "12m",
];

/** Inclusive ISO date range (yyyy-MM-dd). */
export interface KpiRange {
  fromDate: string;
  toDate: string;
}

export interface ByraKpiClientRow {
  companyId: string;
  name: string;
  orgNumber: string | null;
  revenue: number;
  expenses: number;
  result: number;
  /** Net margin in percent, null when revenue is 0. */
  margin: number | null;
  /** Closing balance of 19xx accounts for the current fiscal period. */
  cash: number;
  /** Net 26xx position, positive = att betala (mirrors ruta 49). */
  vatLiability: number;
  unbookedCount: number;
  inboxCount: number;
  nextDeadline: ClientDeadline | null;
  /** True when this client's numbers could not be fetched; render dashes, not zeros. */
  failed: boolean;
}

export interface ByraKpiOverview {
  team: { id: string; name: string };
  role: ClientOverview["role"];
  preset: KpiPeriodPreset;
  range: KpiRange;
  /** Full roster for the company filter chips (unfiltered). */
  allClients: Array<{ companyId: string; name: string }>;
  /** Ids the current filter selects (equals the full roster when unfiltered). */
  selectedIds: string[];
  /** One row per selected client, revenue descending. */
  rows: ByraKpiClientRow[];
  /** Merged monthly income/expense series across the selected clients. */
  months: MonthlyDataPoint[];
}
