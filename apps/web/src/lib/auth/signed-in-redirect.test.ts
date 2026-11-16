import { describe, expect, it, vi } from "vitest";
import {
  keepsSignedInVisitorOnLogin,
  leaveAuthPageSignedIn,
} from "./signed-in-redirect";

describe("leaveAuthPageSignedIn", () => {
  // Accounted's proxy sent a signed-in visitor on /login or /register to safeReturnTo(next, '/').
  it("hard-navigates to an explicit destination", () => {
    const goHome = vi.fn();
    const assign = vi.fn();
    leaveAuthPageSignedIn(
      "/api/mcp-oauth/authorize?client_id=c",
      goHome,
      assign,
    );
    expect(assign).toHaveBeenCalledWith("/api/mcp-oauth/authorize?client_id=c");
    expect(goHome).not.toHaveBeenCalled();
  });

  it("goes to the dashboard without one, or with one back to the auth pages", () => {
    for (const next of ["/", "/login", "/login?next=%2Fx", "/register#a"]) {
      const goHome = vi.fn();
      const assign = vi.fn();
      leaveAuthPageSignedIn(next, goHome, assign);
      expect(goHome).toHaveBeenCalledOnce();
      expect(assign).not.toHaveBeenCalled();
    }
  });
});

describe("keepsSignedInVisitorOnLogin", () => {
  it("keeps a signed-in visitor on a timeout re-login", () => {
    expect(keepsSignedInVisitorOnLogin({ reason: "idle", error: null })).toBe(
      true,
    );
    expect(
      keepsSignedInVisitorOnLogin({ reason: "absolute", error: null }),
    ).toBe(true);
  });

  it("keeps a signed-in visitor on /login?error=auth_error, so the callback notice shows", () => {
    expect(
      keepsSignedInVisitorOnLogin({ reason: null, error: "auth_error" }),
    ).toBe(true);
  });

  it("sends anyone else on", () => {
    expect(keepsSignedInVisitorOnLogin({ reason: null, error: null })).toBe(
      false,
    );
    expect(keepsSignedInVisitorOnLogin({ reason: "other", error: "x" })).toBe(
      false,
    );
  });
});
