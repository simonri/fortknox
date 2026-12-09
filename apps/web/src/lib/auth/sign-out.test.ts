// lib/auth/sign-out.ts, the Fortknox side of ExtensionSandboxLockState's `createClient().auth.signOut()`.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setBrowserRequestToken } from "@/lib/browser/api-auth";
import { setLocalSessionEnder, signOut } from "./sign-out";
import { installCookieJar } from "./test-cookie-jar";

vi.mock("@/lib/api-base-url", () => ({
  apiUrl: (path: string) => `https://api.test${path}`,
  apiBaseUrl: () => "https://api.test",
}));

let fetchMock: ReturnType<typeof vi.fn>;
let ender: ReturnType<typeof vi.fn<() => Promise<void>>>;

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  installCookieJar();
  ender = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
  setLocalSessionEnder(ender);
  setBrowserRequestToken(() => Promise.resolve("tok"));
});

afterEach(() => {
  setLocalSessionEnder(null);
  setBrowserRequestToken(null);
  vi.unstubAllGlobals();
});

describe("signOut", () => {
  it("revokes this session with the registered bearer, then ends the SDK session", async () => {
    fetchMock.mockResolvedValue(json(200, { data: { revoked: true } }));
    expect(await signOut()).toEqual({ error: null });
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("https://api.test/auth/logout");
    expect((init.headers as Record<string, string>).Authorization).toBe(
      "Bearer tok",
    );
    expect(JSON.parse(init.body as string)).toEqual({ scope: "local" });
    expect(ender).toHaveBeenCalledTimes(1);
  });

  it("treats a 401 as already signed out", async () => {
    fetchMock.mockResolvedValue(json(401, { error: { message: "nope" } }));
    expect(await signOut()).toEqual({ error: null });
    expect(ender).toHaveBeenCalledTimes(1);
  });

  it("reports a failure and keeps the SDK session when the server could not be asked", async () => {
    fetchMock.mockRejectedValue(new TypeError("offline"));
    const { error } = await signOut();
    expect(error).toBeInstanceOf(Error);
    expect(ender).not.toHaveBeenCalled();
  });

  it("reports a failure when the SDK session could not be ended", async () => {
    fetchMock.mockResolvedValue(json(200, { data: { revoked: true } }));
    ender.mockRejectedValue(new Error("sdk"));
    expect((await signOut()).error?.message).toBe("sdk");
  });
});
