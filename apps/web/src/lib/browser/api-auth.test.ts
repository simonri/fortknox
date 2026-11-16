import { afterEach, describe, expect, it, vi } from "vitest";
import { apiUrl } from "@/lib/api-base-url";
import { postAction } from "@/lib/browser/post-action";
import { setBrowserRequestToken, withApiAuth } from "./api-auth";

const originalFetch = globalThis.fetch;

afterEach(() => {
  setBrowserRequestToken(null);
  globalThis.fetch = originalFetch;
  vi.unstubAllGlobals();
});

describe("withApiAuth", () => {
  it("adds the bearer token to an API URL", async () => {
    setBrowserRequestToken(() => Promise.resolve("tok"));
    const init = await withApiAuth(apiUrl("/settings/export"), {
      method: "GET",
    });
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer tok");
    expect(init.method).toBe("GET");
  });

  it("never sends the token to another origin", async () => {
    setBrowserRequestToken(() => Promise.resolve("tok"));
    const init = await withApiAuth("https://storage.example.com/file.pdf", {
      method: "GET",
    });
    expect(new Headers(init.headers).get("Authorization")).toBeNull();
  });

  it("resolves a relative URL against the document, as fetch does, so the web app's own origin gets no token", async () => {
    setBrowserRequestToken(() => Promise.resolve("tok"));
    const relative = "/api/settings/booking-templates/export";
    // No document: a relative URL is not an API URL.
    const noDocument = await withApiAuth(relative, { method: "GET" });
    expect(new Headers(noDocument.headers).get("Authorization")).toBeNull();
    // The SPA's own origin: fetch sends the request there, so no token.
    vi.stubGlobal("location", { href: "https://app.example.com/settings" });
    const onSpa = await withApiAuth(relative, { method: "GET" });
    expect(new Headers(onSpa.headers).get("Authorization")).toBeNull();
    // A document on the API's origin resolves the same path to the API, which does get the token.
    vi.stubGlobal("location", { href: apiUrl("/") });
    const onApi = await withApiAuth("/settings/export", { method: "GET" });
    expect(new Headers(onApi.headers).get("Authorization")).toBe("Bearer tok");
  });

  it("sends the request without a token when signed out or the lookup fails", async () => {
    const plain = { method: "POST" };
    expect(await withApiAuth(apiUrl("/x"), plain)).toBe(plain);
    setBrowserRequestToken(() => Promise.reject(new Error("login_required")));
    expect(await withApiAuth(apiUrl("/x"), plain)).toBe(plain);
  });

  it("is what postAction sends", async () => {
    setBrowserRequestToken(() => Promise.resolve("tok"));
    const fetchMock = vi
      .fn()
      .mockResolvedValue(new Response(null, { status: 204 }));
    (globalThis as { fetch: unknown }).fetch = fetchMock;

    await postAction({ url: apiUrl("/skatteverket/tax-payments/x/mark-paid") });

    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer tok");
    expect(init.method).toBe("POST");
  });
});
