// Types-only stub of Accounted's src/lib/bokslut/readiness-aggregator.ts (closing.api.08): the report GET
// /bookkeeping/fiscal-periods/{id}/bokslut-readiness answers, which the year-end wizard (bookkeeping.web.02) renders.
// Closing replaces it with its port. Row: docs/port/manifest/stubs/bookkeeping.csv.

import type { YearEndBlocker, YearEndValidation } from "@/types";

export type ReminderSeverity = "info" | "warning";

export interface BokslutReminder {
  /** Stable id so the UI can suppress duplicates and link to docs. */
  code: string;
  severity: ReminderSeverity;
  /** Swedish, user-facing. */
  message: string;
  /** Optional deep link to the relevant resolution surface. */
  href?: string;
}

export interface BokslutReadinessReport {
  /** Mirrors validateYearEndReadiness.ready: true ⇔ no blocking errors. */
  ready: boolean;
  /** Blocking errors that prevent year-end execution (from year-end-service). */
  blockers: string[];
  /** Same blockers with stable machine codes (same order as `blockers`).
   *  The wizard matches on `code` to attach remediation links; `blockers`
   *  stays as plain strings for existing consumers. */
  blockerItems: YearEndBlocker[];
  /** Non-blocking warnings (from year-end-service). */
  warnings: string[];
  /** Soft reminders (Phase 2+ features not yet shipped, manual steps the user
   *  should consider). Never blockers: surfaced so users know what's manual. */
  reminders: BokslutReminder[];
  /** Convenience counts for the UI header. */
  draftCount: number;
  unexplainedGapCount: number;
  trialBalanceBalanced: boolean;
  /** Bank reconciliation snapshot for the period. */
  reconciliation: {
    is_reconciled: boolean;
    unmatched_transaction_count: number;
    unmatched_gl_line_count: number;
    difference: number;
  } | null;
  /** Period metadata so the UI can show name/dates without an extra fetch. */
  period: {
    id: string;
    name: string;
    period_start: string;
    period_end: string;
    is_closed: boolean;
    locked_at: string | null;
    closing_entry_id: string | null;
  };
  /** Entity type drives which dispositions apply (e.g. bolagsskatt only for AB). */
  entityType:
    | "aktiebolag"
    | "enskild_firma"
    | "ideell_forening"
    | "handelsbolag"
    | "kommanditbolag"
    | "ekonomisk_forening";
  /** The period holds history imported from a previous bookkeeping system
   *  (an imported verifikat or a completed SIE import for the year). The
   *  wizard asks "bokslutet redan gjort i ett tidigare program?" only then. */
  holdsImportedHistory: boolean;
  /** The full raw validation, for callers that want every field. */
  rawValidation: YearEndValidation;
}
