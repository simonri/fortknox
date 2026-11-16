import { describe, expect, it } from "vitest";
import {
  auth0TicketUrl,
  type CallbackAnswer,
  callbackDestination,
  cookieAssignments,
} from "./auth-callback";
import { assuranceLevel, decodeSessionClaims } from "./session-claims";

const answer = (
  redirect: string,
  extra: Partial<CallbackAnswer> = {},
): CallbackAnswer => ({
  redirect,
  set_cookies: [],
  delete_cookies: [],
  ...extra,
});

describe("auth0TicketUrl", () => {
  const env = { domain: "tenant.eu.auth0.com" };

  it("sends a recovery ticket to the tenant's reset page", () => {
    expect(auth0TicketUrl("recovery", "abc", env)).toBe(
      "https://tenant.eu.auth0.com/u/reset-verify?ticket=abc#",
    );
  });

  it("sends every other mail ticket to the verification page, with the configured paths", () => {
    expect(auth0TicketUrl("signup", "t 1", env)).toBe(
      "https://tenant.eu.auth0.com/u/email-verification?ticket=t%201#",
    );
    expect(
      auth0TicketUrl("recovery", "x", {
        domain: "https://tenant.auth0.com/",
        recoveryPath: "/lo/reset",
      }),
    ).toBe("https://tenant.auth0.com/lo/reset?ticket=x#");
  });

  it("keeps the API's own email-change tokens, and does nothing without a tenant", () => {
    expect(auth0TicketUrl("email_change", "x", env)).toBeNull();
    expect(auth0TicketUrl("recovery", "x", { domain: "" })).toBeNull();
  });
});

describe("cookieAssignments", () => {
  it("writes the API's cookies with their attributes and clears the deleted ones", () => {
    expect(
      cookieAssignments(
        answer("/", {
          set_cookies: [
            {
              name: "gnubok-company-id",
              value: "c 1",
              path: "/",
              http_only: true,
              secure: true,
              same_site: "lax",
              max_age: 60,
            },
          ],
          delete_cookies: ["gnubok-invite-token"],
        }),
      ),
    ).toEqual([
      "gnubok-company-id=c%201; path=/; max-age=60; samesite=lax; secure",
      "gnubok-invite-token=; path=/; max-age=0",
    ]);
  });
});

describe("callbackDestination", () => {
  it("follows the API without a page destination", () => {
    expect(callbackDestination(answer("/clients"), null)).toBe("/clients");
    expect(callbackDestination(answer("/clients"), "//evil.com")).toBe(
      "/clients",
    );
  });

  it("goes to the page's destination after a plain sign-in, as the login page did", () => {
    expect(callbackDestination(answer("/"), "/invoices/1")).toBe("/invoices/1");
  });

  it("carries the destination through the MFA step-up", () => {
    expect(callbackDestination(answer("/mfa/verify"), "/invoices/1")).toBe(
      "/mfa/verify?returnTo=%2Finvoices%2F1",
    );
    expect(
      callbackDestination(answer("/mfa/verify?returnTo=%2Fapi%2Fx"), "/y"),
    ).toBe("/mfa/verify?returnTo=%2Fapi%2Fx");
  });

  it("never overrides an accepted invite, a recovery, a failure or the email-change page", () => {
    const invite = answer("/", {
      set_cookies: [{ name: "gnubok-company-id", value: "c" }],
    });
    expect(callbackDestination(invite, "/x")).toBe("/");
    expect(callbackDestination(answer("/reset-password"), "/x")).toBe(
      "/reset-password",
    );
    expect(
      callbackDestination(answer("/login?error=auth_error&flow=signup"), "/x"),
    ).toBe("/login?error=auth_error&flow=signup");
    expect(
      callbackDestination(answer("/auth/email-change?status=done"), "/x"),
    ).toBe("/auth/email-change?status=done");
  });
});

function jwt(payload: Record<string, unknown>): string {
  const encode = (value: unknown) =>
    btoa(
      String.fromCharCode(...new TextEncoder().encode(JSON.stringify(value))),
    )
      .replace(/\+/g, "-")
      .replace(/\//g, "_")
      .replace(/=+$/, "");
  return `${encode({ alg: "RS256" })}.${encode(payload)}.sig`;
}

describe("decodeSessionClaims", () => {
  const ns = "https://fortknox.example/";

  it("reads the post-login Action's namespaced claims", () => {
    const claims = decodeSessionClaims(
      jwt({
        sub: "auth0|1",
        [`${ns}app_metadata`]: { has_password: false, bankid_linked: true },
        [`${ns}amr`]: ["pwd", "mfa"],
        [`${ns}has_verified_factor`]: true,
      }),
      ns,
    );
    expect(claims).toEqual({
      app_metadata: { has_password: false, bankid_linked: true },
      currentLevel: "aal2",
      hasVerifiedFactor: true,
    });
    expect(claims && assuranceLevel(claims)).toEqual({
      currentLevel: "aal2",
      nextLevel: "aal2",
    });
  });

  it("falls back to the bare claim names and reads AAL1 without mfa", () => {
    const claims = decodeSessionClaims(
      jwt({
        amr: ["pwd"],
        has_verified_factor: true,
        app_metadata: { a: "å" },
      }),
      ns,
    );
    expect(claims).toEqual({
      app_metadata: { a: "å" },
      currentLevel: "aal1",
      hasVerifiedFactor: true,
    });
    expect(claims && assuranceLevel(claims)).toEqual({
      currentLevel: "aal1",
      nextLevel: "aal2",
    });
  });

  it("reports nothing for a token it cannot read (dev bearer, no token)", () => {
    expect(decodeSessionClaims("dev:dev@fortknox.local", ns)).toBeNull();
    expect(decodeSessionClaims(undefined, ns)).toBeNull();
    expect(decodeSessionClaims("a.!!!.c", ns)).toBeNull();
    expect(decodeSessionClaims(jwt({}), ns)).toEqual({
      app_metadata: {},
      currentLevel: "aal1",
      hasVerifiedFactor: null,
    });
  });
});
