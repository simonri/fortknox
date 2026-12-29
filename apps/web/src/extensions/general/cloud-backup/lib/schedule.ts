// The card's half of Accounted's src/extensions/general/cloud-backup/lib/schedule.ts; the cron's half is
// api.backup.schedule.
import type { CloudSchedule } from "../types";

const parseMs = (iso: string | null | undefined): number => {
  const ms = iso ? Date.parse(iso) : Number.NaN;
  return Number.isFinite(ms) ? ms : 0;
};

/** A daily backup two days old has missed a night and the retries after it. */
export const STALE_BACKUP_MS = 48 * 60 * 60_000;

/**
 * Automatic backup is on but nothing has been saved for two days. The card
 * says so: it otherwise keeps showing the last attempt as "lyckades" for as
 * long as no attempt gets far enough to record another outcome.
 * `lastSavedAt` is the last-sync record's `at`, which every finished upload
 * and every completed sync moves; before the first one, the connection's age
 * decides. Never before automatic backup has been on for two days.
 */
export function backupIsStale(params: {
  schedule: Pick<CloudSchedule, "enabled" | "enabled_at"> | null;
  lastSavedAt: string | null | undefined;
  connectedAt: string | null | undefined;
  now: Date;
}): boolean {
  if (!params.schedule?.enabled) return false;
  // Switched on today with an old manual backup is not a backup that stopped:
  // the two days count from when automatic backup was last switched on.
  const since = Math.max(
    parseMs(params.lastSavedAt) || parseMs(params.connectedAt),
    parseMs(params.schedule.enabled_at),
  );
  return since > 0 && params.now.getTime() - since > STALE_BACKUP_MS;
}
