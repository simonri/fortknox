// Web copy of the wire types of Accounted's src/lib/import/register-runs.ts; the service is api.sie.register_runs.

export type RegisterKind = "customers" | "suppliers" | "articles";

/**
 * Why the undo left a row in place: a created row something uses, an
 * updated row something has used since the import (an invoice issued to the
 * customer names it with the imported details), an updated row whose
 * changed fields were edited again after the import, or an updated row
 * whose old value is now taken by another row.
 */
export type RegisterUndoKeptReason =
  | "referenced"
  | "used_since_import"
  | "changed_since_import"
  | "conflict";

export interface RegisterUndoKeptRow {
  id: string;
  name: string;
  reason: RegisterUndoKeptReason;
  /** Tables whose rows point at it (invoices, sales_orders, ...), for 'referenced' and 'used_since_import'. */
  referenced_by?: string[] | null;
}

export interface RegisterUndoResult {
  deleted: number;
  restored: number;
  kept: RegisterUndoKeptRow[];
}

/** A run as the import history lists it. */
export interface RegisterImportRunListRow {
  id: string;
  kind: RegisterKind;
  created_count: number;
  updated_count: number;
  created_at: string;
  undone_at: string | null;
  undo_result: RegisterUndoResult | null;
}
