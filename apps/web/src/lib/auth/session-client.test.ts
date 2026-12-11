// Accounted's src/lib/auth/__tests__/session-client.test.ts (the sign-out cases ported early by auth.delta.01, the
// rest by auth.api.05), and the logout route test's "clears the session-bound helper cookies too, and keeps the
// language cookie": in Fortknox the browser holds those cookies. The sign-in case (signInWithPassword) has no
// counterpart: Universal Login signs in. The error-shape cases run through unenrollFactor, which shares the helper
// the sign-in one used.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  fetchSessionUser,
  isInsufficientAal,
  onSignedOutElsewhere,
  signOut,
  signOutAndNavigate,
  signOutEverywhereAndLeave,
  unenrollFactor,
} from "./session-client";
import { installCookieJar } from "./test-cookie-jar";

vi.mock("@/lib/api-base-url", () => ({
  apiUrl: (path: string) => `https://api.test${path}`,
}));

// The generated client with the bearer token is the transport of the reads; here it is the stubbed fetch.
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch: (path: string, init: RequestInit) =>
    globalThis.fetch(`https://api.test${path}`, init),
}));

let fetchMock: ReturnType<typeof vi.fn>;
const token = async () => "tok";

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function sentBody(call = 0): unknown {
  return JSON.parse(
    (fetchMock.mock.calls[call][1] as RequestInit).body as string,
  );
}

beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  installCookieJar();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the request helper", () => {
  it("returns the server error in the { code, message, status } shape classifyAuthError reads", async () => {
    fetchMock.mockResolvedValue(
      json(400, {
        error: {
          code: "invalid_credentials",
          message: "Fel e-post eller lösenord.",
          message_en: "Wrong e-mail or password.",
        },
      }),
    );
    const { error } = await unenrollFactor("f1");
    expect(error).toEqual({
      code: "invalid_credentials",
      message: "Fel e-post eller lösenord.",
      message_en: "Wrong e-mail or password.",
      status: 400,
    });
    const [path, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(path).toBe("https://api.test/auth/mfa/unenroll");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("content-type")).toBe(
      "application/json",
    );
    expect(sentBody()).toEqual({ factorId: "f1" });
  });

  it("maps a plain-string rate-limit body and a network failure", async () => {
    fetchMock.mockResolvedValueOnce(
      json(429, { error: "För många förfrågningar." }),
    );
    expect((await unenrollFactor("f1")).error).toMatchObject({
      message: "För många förfrågningar.",
      status: 429,
    });

    fetchMock.mockRejectedValueOnce(new TypeError("offline"));
    expect((await unenrollFactor("f1")).error).toMatchObject({
      code: "network_error",
      status: 0,
    });
  });

  it("recognises an AAL2 refusal by code or message", () => {
    expect(
      isInsufficientAal({
        code: "insufficient_aal",
        message: "x",
        status: 403,
      }),
    ).toBe(true);
    expect(isInsufficientAal({ message: "AAL2 required", status: 403 })).toBe(
      true,
    );
    expect(isInsufficientAal({ message: "nope", status: 400 })).toBe(false);
    expect(isInsufficientAal(null)).toBe(false);
  });
});

describe("fetchSessionUser", () => {
  it("returns the user, or null without a session", async () => {
    fetchMock.mockResolvedValueOnce(
      json(200, { data: { id: "u1", email: "a@b.se" } }),
    );
    await expect(fetchSessionUser()).resolves.toMatchObject({ id: "u1" });
    expect(fetchMock.mock.calls[0][0]).toBe("https://api.test/auth/me");

    fetchMock.mockResolvedValueOnce(
      json(401, { error: { code: "unauthorized", message: "x" } }),
    );
    await expect(fetchSessionUser()).resolves.toBeNull();
  });
});

describe("signOut (CASA 6.6.1)", () => {
  it("asks the server to revoke this browser's session only, with the bearer token", async () => {
    fetchMock.mockResolvedValue(json(200, { data: { revoked: true } }));

    const result = await signOut(token);

    expect(result).toEqual({ error: null, revoked: true });
    const [path, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(path).toBe("https://api.test/auth/logout");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("authorization")).toBe("Bearer tok");
    expect(sentBody()).toEqual({ scope: "local" });
  });

  it("treats a 401 (session already gone) as success", async () => {
    fetchMock.mockResolvedValue(
      json(401, { error: { code: "SESSION_EXPIRED", message: "x" } }),
    );
    await expect(signOut(token, { scope: "local" })).resolves.toEqual({
      error: null,
      revoked: null,
    });
  });

  it("reports an unreachable server, and still clears the browser", async () => {
    const jar = installCookieJar({ "gnubok-company-id": "c1" });
    fetchMock.mockRejectedValue(new TypeError("offline"));
    const { error } = await signOut(token);
    expect(error?.code).toBe("network_error");
    expect(jar.has("gnubok-company-id")).toBe(false);
  });

  it("reports whether the auth server confirmed the revocation", async () => {
    fetchMock.mockResolvedValueOnce(json(200, { data: { revoked: true } }));
    fetchMock.mockResolvedValueOnce(json(200, { data: { revoked: false } }));

    await expect(signOut(token, { scope: "global" })).resolves.toEqual({
      error: null,
      revoked: true,
    });
    await expect(signOut(token, { scope: "global" })).resolves.toEqual({
      error: null,
      revoked: false,
    });
  });

  it("clears the session-bound helper cookies too, and keeps the language cookie", async () => {
    const jar = installCookieJar({
      "gnubok-company-id": "c1",
      "gnubok-home-ok": "u~h",
      "gnubok-session-timeout": "s",
      "gnubok-session-cookie": "1",
      "gnubok-locale": "sv",
    });
    fetchMock.mockResolvedValue(json(200, { data: { revoked: true } }));

    await signOut(token);

    expect([...jar.keys()]).toEqual(["gnubok-locale"]);
  });

  it("clears the browser storage, keeping only the display preferences", async () => {
    const store = (entries: Record<string, string>) => {
      const items = new Map(Object.entries(entries));
      return {
        items,
        get length() {
          return items.size;
        },
        key: (index: number) => [...items.keys()][index] ?? null,
        removeItem: (key: string) => items.delete(key),
        clear: () => items.clear(),
      };
    };
    const local = store({ theme: "dark", "reports:recent:c-1": "[]" });
    const session = store({ "accounted-support-draft": "Hej" });
    vi.stubGlobal("window", { localStorage: local, sessionStorage: session });
    fetchMock.mockResolvedValue(json(200, { data: { revoked: true } }));

    await signOut(token);

    expect([...local.items.keys()]).toEqual(["theme"]);
    expect(session.items.size).toBe(0);
  });
});

describe("the other tabs", () => {
  it("are told, and clear their own state", async () => {
    const posted: unknown[] = [];
    vi.stubGlobal(
      "BroadcastChannel",
      class {
        onmessage: ((event: { data: unknown }) => void) | null = null;
        postMessage(message: unknown) {
          posted.push(message);
        }
        close() {}
      },
    );
    fetchMock.mockResolvedValue(json(200, { data: { revoked: true } }));

    await signOut(token);

    expect(posted).toEqual([{ type: "signed-out", from: expect.any(String) }]);
  });

  it("are not told of a sign-out the server never received", async () => {
    const posted: unknown[] = [];
    vi.stubGlobal(
      "BroadcastChannel",
      class {
        postMessage(message: unknown) {
          posted.push(message);
        }
        close() {}
      },
    );
    fetchMock.mockRejectedValue(new TypeError("offline"));

    await signOut(token);

    expect(posted).toEqual([]);
  });

  it("onSignedOutElsewhere fires on the announcement only", () => {
    const instances: Array<{
      onmessage: ((event: { data: unknown }) => void) | null;
    }> = [];
    vi.stubGlobal(
      "BroadcastChannel",
      class {
        onmessage: ((event: { data: unknown }) => void) | null = null;
        constructor() {
          instances.push(this);
        }
        postMessage() {}
        close() {}
      },
    );
    const listener = vi.fn();
    const stop = onSignedOutElsewhere(listener);

    instances[0].onmessage?.({ data: { type: "other", from: "another-tab" } });
    instances[0].onmessage?.({
      data: { type: "signed-out", from: "another-tab" },
    });

    expect(listener).toHaveBeenCalledTimes(1);
    stop();
  });

  it("ignores this tab's own announcement (it is already leaving for its own destination)", async () => {
    const instances: Array<{
      onmessage: ((event: { data: unknown }) => void) | null;
    }> = [];
    const posted: unknown[] = [];
    vi.stubGlobal(
      "BroadcastChannel",
      class {
        onmessage: ((event: { data: unknown }) => void) | null = null;
        constructor() {
          instances.push(this);
        }
        postMessage(message: unknown) {
          posted.push(message);
        }
        close() {}
      },
    );
    const listener = vi.fn();
    onSignedOutElsewhere(listener);
    fetchMock.mockResolvedValue(json(200, { data: { revoked: true } }));

    await signOut(token);
    // Deliver the tab's own message to its own listener, as a browser would.
    instances[0].onmessage?.({ data: posted[0] });

    expect(listener).not.toHaveBeenCalled();
  });
});

describe("signOutAndNavigate", () => {
  it("leaves for the destination with a full page load (the Auth0 logout)", async () => {
    const leave = vi.fn();
    fetchMock.mockResolvedValue(json(200, { data: { revoked: true } }));
    await signOutAndNavigate(token, leave, "/login");
    expect(leave).toHaveBeenCalledWith({ returnTo: "/login" });
  });

  it('asks for every device only when told to ("Logga ut från alla enheter")', async () => {
    fetchMock.mockResolvedValue(json(200, { data: { revoked: true } }));

    await signOutAndNavigate(token, vi.fn(), "/login");
    await signOutAndNavigate(token, vi.fn(), "/login", { scope: "global" });

    expect([sentBody(0), sentBody(1)]).toEqual([
      { scope: "local" },
      { scope: "global" },
    ]);
  });
});

describe("signOutEverywhereAndLeave", () => {
  it("ends every session and lands on /login", async () => {
    const leave = vi.fn();
    fetchMock.mockResolvedValue(json(200, { data: { revoked: true } }));

    await signOutEverywhereAndLeave(token, leave);

    expect(sentBody()).toEqual({ scope: "global" });
    expect(leave).toHaveBeenCalledWith({ returnTo: "/login" });
  });

  it("tells /login when the other devices are not confirmed signed out", async () => {
    // The auth server refused the revocation, then the server was not reached at all.
    const leave = vi.fn();
    fetchMock.mockResolvedValueOnce(json(200, { data: { revoked: false } }));
    fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));

    await signOutEverywhereAndLeave(token, leave);
    await signOutEverywhereAndLeave(token, leave);

    expect(leave.mock.calls).toEqual([
      [{ returnTo: "/login?reason=everywhere_unconfirmed" }],
      [{ returnTo: "/login?reason=everywhere_unconfirmed" }],
    ]);
  });
});
