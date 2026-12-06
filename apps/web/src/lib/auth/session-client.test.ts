// Accounted's src/lib/auth/__tests__/session-client.test.ts, the sign-out cases (ported early by auth.delta.01), and
// the logout route test's "clears the session-bound helper cookies too, and keeps the language cookie": in Fortknox
// the browser holds those cookies.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { signOut, signOutEverywhereAndLeave } from "./session-client";
import { installCookieJar } from "./test-cookie-jar";

vi.mock("@/lib/api-base-url", () => ({
  apiUrl: (path: string) => `https://api.test${path}`,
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
