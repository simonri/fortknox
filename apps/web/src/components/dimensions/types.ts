/**
 * Accounted's src/components/dimensions/types.ts (ledger.web.01): the registry DTOs the verifikat page
 * (bookkeeping.web.01) reads through useDimensions and dimensionDisplayName, copied as types only; ledger ports the
 * file whole (with the rule DTOs) and keeps these. Row: docs/port/manifest/stubs/bookkeeping.csv.
 */

export interface DimensionValueDto {
  id: string;
  code: string;
  name: string;
  is_active: boolean;
  start_date: string | null;
  end_date: string | null;
}

export interface DimensionDto {
  id: string;
  /** SIE #DIM number (1 = Kostnadsställe, 6 = Projekt, 20+ = custom). */
  sie_dim_no: number;
  name: string;
  resets_annually: boolean;
  is_system: boolean;
  is_active: boolean;
  sort_order: number;
  /** SIE #UNDERDIM parent — the sie_dim_no of the parent dimension, or null. */
  parent_sie_dim_no: number | null;
  /** Sorted by code by the API. */
  values: DimensionValueDto[];
}

// The rule DTOs, copied as types only for EditAccountDialog (bookkeeping.web.03).
export type DimensionRuleType = "required" | "default" | "fixed";

/**
 * Per-account dimension rule as served by GET /api/dimensions/rules —
 * a flattened join row (rule + dimension + optional pinned value).
 */
export interface AccountDimensionRuleDto {
  account_dimension_rule_id: string;
  account_number: string;
  dimension_id: string;
  sie_dim_no: number;
  dimension_name: string;
  rule_type: DimensionRuleType;
  value_id: string | null;
  value_code: string | null;
  value_name: string | null;
  is_active: boolean;
}
