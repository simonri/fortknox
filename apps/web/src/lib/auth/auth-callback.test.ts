import { describe, expect, it, vi } from "vitest";
import {
  auth0TicketUrl,
  type CallbackAnswer,
  callbackDestination,
  cookieAssignments,
  type FinishCallbackDeps,
  finishCallback,
} from "./auth-callback";
import { holdConfirmLinkToken, takeConfirmLinkToken } from "./confirm-link";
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

  it("sends an invite ticket to the reset page: it is a password-change ticket", () => {
    expect(auth0TicketUrl("invite", "inv1", env)).toBe(
      "https://tenant.eu.auth0.com/u/reset-verify?ticket=inv1#",
    );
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
    const teamInvite = answer("/clients", {
      delete_cookies: ["gnubok-invite-token"],
    });
    expect(callbackDestination(teamInvite, "/x")).toBe("/clients");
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

describe("finishCallback", () => {
  function run(
    query: string,
    getAccessToken: (() => Promise<string | undefined>) | null,
    response: { ok: boolean; status?: number; json?: unknown } = {
      ok: true,
      json: { redirect: "/", set_cookies: [], delete_cookies: [] },
    },
    extra: Partial<FinishCallbackDeps> = {},
  ) {
    const fetchMock = vi.fn(async (_url: string, _init: RequestInit) => ({
      ok: response.ok,
      status: response.status ?? 200,
      json: async () => response.json,
    }));
    const navigate = vi.fn();
    const writeCookie = vi.fn();
    const done = finishCallback(new URLSearchParams(query), {
      getAccessToken,
      fetch: fetchMock as unknown as typeof fetch,
      navigate,
      writeCookie,
      readInviteCookie: () => "inv",
      host: "app.fortknox.example",
      ...extra,
    });
    return { done, fetchMock, navigate, writeCookie };
  }

  /** The confirm click on /auth/confirm, with `held` as the token the callback held (null: gone). */
  function click(
    query: string,
    held: string | null,
    getAccessToken: (() => Promise<string | undefined>) | null = null,
  ) {
    const takeHeldToken = vi.fn(() => held);
    return {
      ...run(query, getAccessToken, undefined, {
        confirmClick: true,
        takeHeldToken,
      }),
      takeHeldToken,
    };
  }

  it("sends the signed-in session's bearer with the callback query", async () => {
    const { done, fetchMock, navigate } = run(
      "next=%2F&flow=oauth",
      async () => "token-1",
    );
    await done;
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/auth\/callback$/);
    expect(new Headers(init.headers).get("Authorization")).toBe(
      "Bearer token-1",
    );
    expect(JSON.parse(init.body as string)).toMatchObject({
      next: "/",
      flow: "oauth",
      invite_token: "inv",
      host: "app.fortknox.example",
    });
    expect(navigate).toHaveBeenCalledWith("/");
  });

  it("sends no bearer without a session (an email-change link from a signed-out mailbox)", async () => {
    const { done, fetchMock } = click("type=email_change", "t");
    await done;
    const [, init] = fetchMock.mock.calls[0];
    expect(new Headers(init.headers).has("Authorization")).toBe(false);
    expect(JSON.parse(init.body as string)).toMatchObject({
      token_hash: "t",
      type: "email_change",
      confirm_click: true,
    });
  });

  it("forwards an Auth0 ticket on the click without calling the API", async () => {
    vi.stubEnv("FORTKNOX_AUTH0_DOMAIN", "tenant.auth0.com");
    try {
      const { done, fetchMock, navigate } = click(
        "type=recovery&next=/reset-password",
        "tk",
      );
      await done;
      expect(fetchMock).not.toHaveBeenCalled();
      expect(navigate).toHaveBeenCalledWith(
        "https://tenant.auth0.com/u/reset-verify?ticket=tk#",
      );
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("writes the answer's cookies and applies the page's destination", async () => {
    const { done, navigate, writeCookie } = run(
      "next=%2Fx&returnTo=%2Fx&method=password",
      async () => "t",
      {
        ok: true,
        json: {
          redirect: "/mfa/verify",
          set_cookies: [{ name: "a", value: "b" }],
          delete_cookies: [],
        },
      },
    );
    await done;
    expect(writeCookie).toHaveBeenCalledWith("a=b; path=/");
    expect(navigate).toHaveBeenCalledWith("/mfa/verify?returnTo=%2Fx");
  });

  it("lands on the login error when the API step fails", async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const { done, navigate } = run("flow=oauth", async () => "t", {
      ok: false,
      status: 500,
    });
    await done;
    expect(navigate).toHaveBeenCalledWith("/login?error=auth_error&flow=oauth");
    error.mockRestore();
  });

  it("re-reads the token before navigating when the API changed the account's claims", async () => {
    const order: string[] = [];
    const refreshSession = vi.fn(async () => {
      order.push("refresh");
    });
    const navigate = vi.fn(() => {
      order.push("navigate");
    });
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        redirect: "/",
        set_cookies: [],
        delete_cookies: [],
        refresh_session: true,
      }),
    }));
    await finishCallback(new URLSearchParams("next=%2F"), {
      getAccessToken: async () => "t",
      fetch: fetchMock as unknown as typeof fetch,
      navigate,
      writeCookie: vi.fn(),
      readInviteCookie: () => null,
      refreshSession,
      host: "app.fortknox.example",
    });
    expect(order).toEqual(["refresh", "navigate"]);
  });

  it("ends the Auth0 session on the way to the error notice when the post-login step fails", async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    for (const response of [
      { ok: false, status: 502, json: async () => ({}) },
      {
        ok: true,
        status: 200,
        json: async () => ({
          redirect: "/login?error=auth_error&flow=signup",
          set_cookies: [],
          delete_cookies: [],
        }),
      },
    ]) {
      const endSession = vi.fn();
      const navigate = vi.fn();
      await finishCallback(new URLSearchParams("next=%2F"), {
        getAccessToken: async () => "t",
        fetch: (async () => response) as unknown as typeof fetch,
        navigate,
        writeCookie: vi.fn(),
        readInviteCookie: () => null,
        endSession,
        host: "app.fortknox.example",
      });
      expect(endSession).toHaveBeenCalledWith(
        "/login?error=auth_error&flow=signup",
      );
      expect(navigate).not.toHaveBeenCalled();
    }
    error.mockRestore();
  });

  it("only navigates to the error notice when no session came out of the sign-in", async () => {
    const endSession = vi.fn();
    const navigate = vi.fn();
    await finishCallback(new URLSearchParams("flow=oauth"), {
      getAccessToken: null,
      fetch: (async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          redirect: "/login?error=auth_error&flow=oauth",
          set_cookies: [],
          delete_cookies: [],
        }),
      })) as unknown as typeof fetch,
      navigate,
      writeCookie: vi.fn(),
      readInviteCookie: () => null,
      endSession,
      host: "app.fortknox.example",
    });
    expect(endSession).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith("/login?error=auth_error&flow=oauth");
  });

  it("keeps the cached token when the answer asks for nothing", async () => {
    const refreshSession = vi.fn(async () => {});
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        redirect: "/",
        set_cookies: [],
        delete_cookies: [],
      }),
    }));
    await finishCallback(new URLSearchParams("next=%2F"), {
      getAccessToken: async () => "t",
      fetch: fetchMock as unknown as typeof fetch,
      navigate: vi.fn(),
      writeCookie: vi.fn(),
      readInviteCookie: () => null,
      refreshSession,
      host: "app.fortknox.example",
    });
    expect(refreshSession).not.toHaveBeenCalled();
  });
});

describe("finishCallback: an emailed token link waits for the click", () => {
  // The shape the Send Email hook builds: redirect_to's query, then the token.
  const RECOVERY_LINK = "next=%2Freset-password&token_hash=abc&type=recovery";

  function open(query: string, hold: (token: string) => void) {
    const fetchMock = vi.fn();
    const navigate = vi.fn();
    const done = finishCallback(new URLSearchParams(query), {
      getAccessToken: null,
      fetch: fetchMock as unknown as typeof fetch,
      navigate,
      holdToken: hold,
      readInviteCookie: () => null,
      host: "app.fortknox.example",
    });
    return { done, fetchMock, navigate };
  }

  it("holds the token and sends the browser to /auth/confirm without spending it", async () => {
    const hold = vi.fn();
    const { done, fetchMock, navigate } = open(RECOVERY_LINK, hold);
    await done;
    expect(hold).toHaveBeenCalledWith("abc");
    expect(fetchMock).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith(
      "/auth/confirm?next=%2Freset-password&type=recovery",
    );
  });

  it("leaves the link working through the opens a mail system makes before the click", async () => {
    // A scanner's open on delivery and another just before the user's own click: each only holds the token again.
    const store = new Map<string, string>();
    const storage = {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => store.set(key, value),
      removeItem: (key: string) => store.delete(key),
    } as unknown as Storage;
    const hold = (token: string) =>
      holdConfirmLinkToken(token, Date.now(), storage);
    for (let i = 0; i < 2; i++) {
      const { done, fetchMock } = open(RECOVERY_LINK, hold);
      await done;
      expect(fetchMock).not.toHaveBeenCalled();
    }

    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        redirect: "/auth/email-change?status=done",
        set_cookies: [],
        delete_cookies: [],
      }),
    }));
    await finishCallback(new URLSearchParams("type=email_change"), {
      getAccessToken: null,
      confirmClick: true,
      takeHeldToken: () => takeConfirmLinkToken(Date.now(), storage),
      fetch: fetchMock as unknown as typeof fetch,
      navigate: vi.fn(),
      readInviteCookie: () => null,
      host: "app.fortknox.example",
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [, init] = fetchMock.mock.calls[0] as unknown as [
      string,
      RequestInit,
    ];
    expect(JSON.parse(init.body as string).token_hash).toBe("abc");
    // The click took the held token: a second click finds none.
    expect(takeConfirmLinkToken(Date.now(), storage)).toBeNull();
  });

  it("treats a click without a held token as a dead link and never forwards a ticket", async () => {
    vi.stubEnv("FORTKNOX_AUTH0_DOMAIN", "tenant.auth0.com");
    try {
      const fetchMock = vi.fn(async () => ({
        ok: true,
        status: 200,
        json: async () => ({
          redirect: "/login?error=auth_error&flow=recovery",
          set_cookies: [],
          delete_cookies: [],
        }),
      }));
      const navigate = vi.fn();
      // A token_hash in the query of the click is not a held token.
      await finishCallback(
        new URLSearchParams(
          "next=%2Freset-password&type=recovery&token_hash=abc",
        ),
        {
          getAccessToken: null,
          confirmClick: true,
          takeHeldToken: () => null,
          fetch: fetchMock as unknown as typeof fetch,
          navigate,
          readInviteCookie: () => null,
          host: "app.fortknox.example",
        },
      );
      const [, init] = fetchMock.mock.calls[0] as unknown as [
        string,
        RequestInit,
      ];
      expect(JSON.parse(init.body as string)).toMatchObject({
        token_hash: null,
        confirm_click: true,
        type: "recovery",
      });
      expect(navigate).toHaveBeenCalledWith(
        "/login?error=auth_error&flow=recovery",
      );
    } finally {
      vi.unstubAllEnvs();
    }
  });
});

describe("finishCallback: the pending invite after a login or MFA verify", () => {
  // Accounted's handlePasswordLogin and MfaVerify handleVerify ran acceptPendingInvite() (POST /api/team/accept):
  // accepted landed on '/', any problem showed the invite toast and the page went on.
  function run(
    query: string,
    callbackAnswer: CallbackAnswer,
    acceptStatus = 200,
    inviteCookie: string | null = "inv",
  ) {
    const fetchMock = vi.fn(async (url: string, _init: RequestInit) => {
      if (url.endsWith("/team/accept")) {
        return {
          ok: acceptStatus < 300,
          status: acceptStatus,
          json: async () => ({}),
        };
      }
      return { ok: true, status: 200, json: async () => callbackAnswer };
    });
    const navigate = vi.fn();
    const stashInviteProblem = vi.fn();
    const done = finishCallback(new URLSearchParams(query), {
      getAccessToken: async () => "token-1",
      fetch: fetchMock as unknown as typeof fetch,
      navigate,
      writeCookie: vi.fn(),
      readInviteCookie: () => inviteCookie,
      stashInviteProblem,
      host: "app.fortknox.example",
    });
    return { done, fetchMock, navigate, stashInviteProblem };
  }

  const acceptCalls = (fetchMock: ReturnType<typeof vi.fn>) =>
    fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith("/team/accept"),
    );

  it("keeps the toast for a spent invite and goes on to the page's destination", async () => {
    const { done, fetchMock, navigate, stashInviteProblem } = run(
      "next=%2Fx&returnTo=%2Fx&method=password",
      answer("/"),
      410,
    );
    await done;
    const [[, init]] = acceptCalls(fetchMock);
    expect(JSON.parse(init.body as string)).toEqual({ token: "inv" });
    expect(new Headers(init.headers).get("Authorization")).toBe(
      "Bearer token-1",
    );
    expect(stashInviteProblem).toHaveBeenCalledWith("spent");
    expect(navigate).toHaveBeenCalledWith("/x");
  });

  it("keeps the toast for an invite addressed to another account, after the MFA step-up", async () => {
    const { done, navigate, stashInviteProblem } = run(
      "next=%2F&returnTo=%2F&step=mfa_verify",
      answer("/select-company"),
      403,
    );
    await done;
    expect(stashInviteProblem).toHaveBeenCalledWith("wrong_email");
    expect(navigate).toHaveBeenCalledWith("/select-company");
  });

  it("keeps the toast for a transient failure, as Accounted showed every problem", async () => {
    const { done, stashInviteProblem } = run(
      "method=password",
      answer("/"),
      503,
    );
    await done;
    expect(stashInviteProblem).toHaveBeenCalledWith("retryable");
  });

  it("lands on '/' when the invite is accepted here", async () => {
    const { done, navigate, stashInviteProblem } = run(
      "next=%2Fx&returnTo=%2Fx&method=password",
      answer("/"),
      200,
    );
    await done;
    expect(stashInviteProblem).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith("/");
  });

  it("leaves an invite the API settled, the MFA step-up and other callbacks alone", async () => {
    const cases = [
      run(
        "method=password",
        answer("/", { delete_cookies: ["gnubok-invite-token"] }),
      ),
      run(
        "method=password",
        answer("/", {
          set_cookies: [{ name: "gnubok-company-id", value: "c1" }],
          delete_cookies: ["gnubok-invite-token"],
        }),
      ),
      run("next=%2Fx&returnTo=%2Fx&method=password", answer("/mfa/verify")),
      run("method=password", answer("/login?error=auth_error&flow=signup")),
      run("next=%2F&flow=oauth", answer("/")),
      // /mfa/enroll returns with returnTo too; Accounted's enrolment never settled an invite.
      run("next=%2Fx&returnTo=%2Fx", answer("/")),
      run("method=password", answer("/"), 200, null),
    ];
    for (const { done, fetchMock, stashInviteProblem } of cases) {
      await done;
      expect(acceptCalls(fetchMock)).toEqual([]);
      expect(stashInviteProblem).not.toHaveBeenCalled();
    }
  });
});
