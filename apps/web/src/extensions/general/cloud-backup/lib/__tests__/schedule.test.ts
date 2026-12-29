import { describe, expect, it } from "vitest";
import type { CloudSchedule } from "../../types";
import { backupIsStale } from "../schedule";

function makeSchedule(overrides: Partial<CloudSchedule> = {}): CloudSchedule {
  return {
    enabled: true,
    hour_utc: 3,
    last_auto_sync_at: null,
    last_auto_sync_status: null,
    last_auto_sync_error: null,
    ...overrides,
  };
}

// Fixed reference: 2026-07-12 12:30 UTC.
const NOW = new Date("2026-07-12T12:30:00.000Z");

describe("backupIsStale", () => {
  const on = makeSchedule();
  it("is true when automatic backup is on and nothing was saved for two days", () => {
    expect(
      backupIsStale({
        schedule: on,
        lastSavedAt: "2026-07-10T12:00:00.000Z",
        connectedAt: null,
        now: NOW,
      }),
    ).toBe(true);
    expect(
      backupIsStale({
        schedule: on,
        lastSavedAt: "2026-07-11T03:05:00.000Z",
        connectedAt: null,
        now: NOW,
      }),
    ).toBe(false);
  });

  it("is false with automatic backup off: a manual backup has no promised age", () => {
    expect(
      backupIsStale({
        schedule: makeSchedule({ enabled: false }),
        lastSavedAt: "2026-06-01T12:00:00.000Z",
        connectedAt: null,
        now: NOW,
      }),
    ).toBe(false);
    expect(
      backupIsStale({
        schedule: null,
        lastSavedAt: "2026-06-01T12:00:00.000Z",
        connectedAt: null,
        now: NOW,
      }),
    ).toBe(false);
  });

  it("does not warn right after automatic backup is switched on over an old manual backup", () => {
    const lastSavedAt = "2026-07-01T12:00:00.000Z";
    expect(
      backupIsStale({
        schedule: makeSchedule({ enabled_at: "2026-07-12T09:00:00.000Z" }),
        lastSavedAt,
        connectedAt: null,
        now: NOW,
      }),
    ).toBe(false);
    // Two days on with nothing saved is a backup that does not run.
    expect(
      backupIsStale({
        schedule: makeSchedule({ enabled_at: "2026-07-10T09:00:00.000Z" }),
        lastSavedAt,
        connectedAt: null,
        now: NOW,
      }),
    ).toBe(true);
  });

  it("before the first backup, counts from the day the destination was connected", () => {
    expect(
      backupIsStale({
        schedule: on,
        lastSavedAt: null,
        connectedAt: "2026-07-12T09:00:00.000Z",
        now: NOW,
      }),
    ).toBe(false);
    expect(
      backupIsStale({
        schedule: on,
        lastSavedAt: null,
        connectedAt: "2026-07-09T09:00:00.000Z",
        now: NOW,
      }),
    ).toBe(true);
  });
});
