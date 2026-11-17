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
