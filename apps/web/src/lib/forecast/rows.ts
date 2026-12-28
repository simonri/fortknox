/**
 * The forecast rows' vocabulary and the row the API answers, for the Likviditetsprognos page (src/lib/forecast/rows.ts;
 * the service is api.reports.forecast_rows).
 */
export const FORECAST_ROW_CATEGORIES = [
  "revenue",
  "payroll",
  "tax",
  "rent",
  "loan",
  "other",
] as const;
export const FORECAST_ROW_CONFIDENCES = ["firm", "likely", "possible"] as const;

export interface ForecastRowView {
  cash_forecast_row_id: string;
  expected_date: string;
  amount: number;
  direction: "in" | "out";
  currency: string;
  category: (typeof FORECAST_ROW_CATEGORIES)[number];
  source: "manual" | "api" | "mcp" | "pms";
  external_source: string | null;
  external_id: string | null;
  confidence: (typeof FORECAST_ROW_CONFIDENCES)[number];
  dimension_value_id: string | null;
  invoice_id: string | null;
  supplier_invoice_id: string | null;
  status: "open" | "realised" | "superseded" | "cancelled";
  matched_transaction_id: string | null;
  note: string | null;
  created_at: string;
  updated_at: string;
}
