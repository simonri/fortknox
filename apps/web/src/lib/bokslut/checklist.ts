// Types-only stub of Accounted's src/lib/bokslut/checklist.ts (closing.api.04): the checklist shapes GET/PATCH
// /bookkeeping/fiscal-periods/{id}/bokslut-checklist answer, which BokslutChecklist (bookkeeping.web.02) renders.
// Closing replaces it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

export type ChecklistState = "open" | "done" | "not_applicable";
export type ChecklistGroup =
  | "avstamning"
  | "periodisering"
  | "vardering"
  | "dispositioner"
  | "kontroll"
  | "rapportering";

export interface ChecklistItemDef {
  key: string;
  group: ChecklistGroup;
  label_sv: string;
  label_en: string;
  hint_sv?: string;
  hint_en?: string;
  /** True when the system computes the state itself; a stored row still overrides. */
  auto: boolean;
  /** Where the work is done. */
  href?: string;
}

export interface ChecklistItem extends ChecklistItemDef {
  /** What the system computes, null for manual items or when it could not be computed. */
  auto_state: ChecklistState | null;
  /** The stored row's state, null when nobody has touched the item. */
  stored_state: ChecklistState | null;
  /** stored_state, else auto_state, else open. */
  effective_state: ChecklistState;
  note: string | null;
  done_by: string | null;
  done_at: string | null;
}

export interface BokslutChecklist {
  period: {
    id: string;
    name: string;
    period_start: string;
    period_end: string;
  };
  items: ChecklistItem[];
  summary: {
    total: number;
    done: number;
    not_applicable: number;
    open: number;
  };
}
