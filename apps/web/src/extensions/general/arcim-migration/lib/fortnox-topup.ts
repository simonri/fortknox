/**
 * Stub of Accounted's src/extensions/general/arcim-migration/lib/fortnox-topup.ts (import_export.api.17): the view of
 * the nightly top-up that the wizard and FortnoxTopupSwitch import type-only, copied from the TS. The import_export
 * module ports the file and replaces this one.
 */

export interface FortnoxTopupReason {
  code: string;
  message: string;
  message_en?: string;
}

export type FortnoxTopupOutcome =
  | "running"
  | "added"
  | "nothing_new"
  | "failed"
  | "stopped";

export interface FortnoxTopupRun {
  settingChangedAt: string;
  startedAt: string;
  finishedAt: string | null;
  outcome: FortnoxTopupOutcome;
  added: number;
  skippedDuplicates: number;
  skippedReversed: number;
  failures: number;
  reason: FortnoxTopupReason | null;
  importId?: string;
}

export interface FortnoxTopupView {
  consentId: string;
  enabled: boolean;
  lastRun: FortnoxTopupRun | null;
}
