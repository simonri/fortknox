/** The nightly Fortnox top-up as the status route answers it (api.migration_providers.fortnox_topup). */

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
