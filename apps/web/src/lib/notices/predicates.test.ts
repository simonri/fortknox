import { describe, expect, it } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import {
  expiringBankConnectionsFrom,
  skvAuthErrorNeedsReconnect,
  skvConnectionState,
  skvStatusNeedsReconnect,
} from "./predicates";

// The pure predicates and the message cases of Accounted's src/lib/notices/__tests__/categories.test.ts. The detectors
// are the API's: services/api/src/api/tests/agent/test_notices.py.

const NOW = new Date("2026-08-19T12:00:00Z");
const HOUR = 60 * 60 * 1000;

describe("expiringBankConnectionsFrom (pure day-math)", () => {
  const expiring = (hours: number | null) =>
    expiringBankConnectionsFrom(
      [
        {
          id: "c1",
          bank_name: "SEB",
          consent_expires:
            hours === null
              ? null
              : new Date(NOW.getTime() + hours * HOUR).toISOString(),
        },
      ],
      NOW,
    );

  it("includes a consent expiring in exactly 14 days", () => {
    expect(expiring(14 * 24)).toEqual([
      { id: "c1", bank_name: "SEB", days_left: 14 },
    ]);
  });
  it("excludes 15 days, an expired consent and a row without a date", () => {
    expect(expiring(15 * 24)).toEqual([]);
    expect(expiring(-24)).toEqual([]);
    expect(expiring(null)).toEqual([]);
  });
  it("rounds partial days up (1 hour left = 1 day)", () => {
    expect(expiring(1)).toEqual([{ id: "c1", bank_name: "SEB", days_left: 1 }]);
  });
});

describe("skvStatusNeedsReconnect (pure)", () => {
  it.each([
    [{ connected: true, needsReconsent: true }, true],
    [{ connected: true, expired: true, canRefresh: false }, true],
    [{ connected: true, expired: true, canRefresh: true }, false],
    [{ connected: false, needsReconsent: true }, false],
    [{ connected: true, disabled: true, needsReconsent: true }, false],
    [{ connected: true, ombud: true, needsReconsent: true }, false],
    [{ connected: true, ombud: true, expired: true, canRefresh: false }, false],
  ])("%j is %s", (status, reconnect) => {
    expect(skvStatusNeedsReconnect(status)).toBe(reconnect);
  });
});

// A stored session is not a working one (crm#1622).
describe("skvConnectionState (pure)", () => {
  it("a dead stored session is reconnect, never connected", () => {
    expect(
      skvConnectionState({
        connected: true,
        needsReconsent: true,
        expired: true,
        canRefresh: false,
      }),
    ).toBe("reconnect");
    expect(
      skvConnectionState({ connected: true, expired: true, canRefresh: false }),
    ).toBe("reconnect");
  });
  it("a live or still refreshable session is connected", () => {
    expect(
      skvConnectionState({ connected: true, expired: false, canRefresh: true }),
    ).toBe("connected");
    expect(
      skvConnectionState({ connected: true, expired: true, canRefresh: true }),
    ).toBe("connected");
  });
  it("no session is off, unless the company reads on the ombud grant", () => {
    expect(skvConnectionState({ connected: false })).toBe("off");
    expect(skvConnectionState({ connected: false, ombud: true })).toBe(
      "connected",
    );
    expect(
      skvConnectionState({
        connected: true,
        ombud: true,
        needsReconsent: true,
      }),
    ).toBe("connected");
  });
});

describe("skvAuthErrorNeedsReconnect (pure)", () => {
  it("treats 401 with a non-NOT_CONNECTED code as reconnect", () => {
    expect(skvAuthErrorNeedsReconnect(401, "SESSION_EXPIRED")).toBe(true);
    expect(skvAuthErrorNeedsReconnect(401, undefined)).toBe(true);
  });
  it("treats 401 NOT_CONNECTED as not-connected, not reconnect", () => {
    expect(skvAuthErrorNeedsReconnect(401, "NOT_CONNECTED")).toBe(false);
  });
  it("never fires on non-401 statuses", () => {
    expect(skvAuthErrorNeedsReconnect(500, "SESSION_EXPIRED")).toBe(false);
  });
});

describe("the wording in both locales", () => {
  it.each([
    "bank_switch_stopped_one",
    "bank_switch_stopped_one_unnamed",
    "bank_switch_stopped_many",
    "bank_uncovered_stopped_one",
    "bank_uncovered_stopped_one_unnamed",
    "bank_uncovered_stopped_many",
  ] as const)(
    "%s says past the deadline that the connection has ended",
    (key) => {
      expect(sv.notices[key]).toContain("upphört");
      expect(en.notices[key]).toContain("ended");
    },
  );
  it("says so on the Att göra row too", () => {
    expect(sv.dashboard.row_bank_switch_stopped).toContain("har upphört");
    expect(en.dashboard.row_bank_switch_stopped).toContain("has ended");
  });
  it.each(["pos_action_one", "pos_action_many", "pos_action_action"] as const)(
    "has %s",
    (key) => {
      expect(sv.notices[key]).toBeTruthy();
      expect(en.notices[key]).toBeTruthy();
    },
  );
});
