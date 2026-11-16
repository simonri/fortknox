/**
 * The session-timeout controller's pure parts (auth.web.02). Accounted had no test for
 * src/components/auth/SessionTimeoutController.tsx; these pin the rules it inlined and Fortknox's body-first reason.
 */
import { describe, expect, it } from "vitest";
import {
  expiredReason,
  sessionExpiredLoginUrl,
  timeoutDeadline,
  toLocalClock,
} from "./session-timeout-client";
import type { SessionTimeoutClientState } from "./session-timeout-shared";

const state: SessionTimeoutClientState = {
  enabled: true,
  idleTimeoutMs: 30 * 60_000,
  absoluteTimeoutMs: 12 * 60 * 60_000,
  warningMs: 60_000,
  serverNow: 1_000_000,
  startedAt: 0,
  lastActivityAt: 500_000,
  method: "password",
};

describe("timeoutDeadline", () => {
  it("is the idle deadline when it comes first", () => {
    expect(timeoutDeadline(state, 1_000_000)).toEqual({
      at: 1_000_000 + 30 * 60_000,
      reason: "idle",
    });
  });

  it("is the absolute deadline when it comes first, and on a tie", () => {
    const late = 12 * 60 * 60_000;
    expect(timeoutDeadline(state, late)).toEqual({
      at: 12 * 60 * 60_000,
      reason: "absolute",
    });
    expect(timeoutDeadline(state, 12 * 60 * 60_000 - 30 * 60_000)).toEqual({
      at: 12 * 60 * 60_000,
      reason: "absolute",
    });
  });

  it("ignores a disabled limit", () => {
    expect(
      timeoutDeadline({ ...state, absoluteTimeoutMs: 0 }, 100 * 60 * 60_000),
    ).toEqual({ at: 100 * 60 * 60_000 + 30 * 60_000, reason: "idle" });
    expect(timeoutDeadline({ ...state, idleTimeoutMs: 0 }, 0)).toEqual({
      at: 12 * 60 * 60_000,
      reason: "absolute",
    });
    expect(
      timeoutDeadline({ ...state, idleTimeoutMs: 0, absoluteTimeoutMs: 0 }, 0),
    ).toEqual({ at: Number.POSITIVE_INFINITY, reason: "absolute" });
  });
});

describe("expiredReason", () => {
  const header = (value: string) =>
    new Headers({ "x-session-timeout-reason": value });

  it("reads the body's error.reason first", () => {
    expect(
      expiredReason(
        { error: { code: "SESSION_EXPIRED", reason: "idle" } },
        new Headers(),
      ),
    ).toBe("idle");
    expect(
      expiredReason({ error: { reason: "absolute" } }, header("idle")),
    ).toBe("absolute");
  });

  it("falls back to the header when the body carries no reason", () => {
    expect(expiredReason({ error: "Unauthorized" }, header("idle"))).toBe(
      "idle",
    );
    expect(expiredReason(undefined, header("idle"))).toBe("idle");
  });

  it("is absolute for anything but idle", () => {
    expect(expiredReason(undefined, new Headers())).toBe("absolute");
    expect(expiredReason({ error: { reason: "other" } }, null)).toBe(
      "absolute",
    );
  });
});

describe("sessionExpiredLoginUrl", () => {
  const origin = "https://app.example.se";

  it("carries reason, method and the page as next", () => {
    const url = new URL(
      sessionExpiredLoginUrl(
        { origin, pathname: "/invoices", search: "?status=draft" },
        "idle",
        "bankid",
      ),
    );
    expect(url.origin + url.pathname).toBe(`${origin}/login`);
    expect(url.searchParams.get("reason")).toBe("idle");
    expect(url.searchParams.get("method")).toBe("bankid");
    expect(url.searchParams.get("next")).toBe("/invoices?status=draft");
  });

  it("leaves out next on the root", () => {
    const url = new URL(
      sessionExpiredLoginUrl(
        { origin, pathname: "/", search: "" },
        "absolute",
        "password",
      ),
    );
    expect(url.searchParams.has("next")).toBe(false);
    expect(url.search).toBe("?reason=absolute&method=password");
  });
});

describe("toLocalClock", () => {
  it("shifts the server times by the clock offset", () => {
    expect(toLocalClock(state, 1_000_250)).toEqual({
      ...state,
      startedAt: 250,
      lastActivityAt: 500_250,
      serverNow: 1_000_250,
    });
  });
});
