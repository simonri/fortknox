import { describe, expect, it, vi } from "vitest";
import {
  BANK_CALLBACK_FALLBACK,
  finishBankCallback,
} from "./enable-banking-callback";

function answer(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

describe("finishBankCallback", () => {
  it("calls the API route of the same path with the bearer and JSON accept, then navigates to its answer", async () => {
    const fetch = vi.fn(async () =>
      answer({
        redirect: "https://app.example/settings/banking?select_accounts=c1",
      }),
    );
    const navigate = vi.fn();
    await finishBankCallback("?code=abc&state=s1", {
      getAccessToken: async () => "tok",
      fetch: fetch as unknown as typeof globalThis.fetch,
      navigate,
      opener: () => null,
    });
    const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(
      url.endsWith("/extensions/enable-banking/callback?code=abc&state=s1"),
    ).toBe(true);
    expect(init.headers).toEqual({
      Accept: "application/json",
      Authorization: "Bearer tok",
    });
    expect(navigate).toHaveBeenCalledWith(
      "https://app.example/settings/banking?select_accounts=c1",
    );
  });

  it("sends no bearer when signed out, so the API answers its login bounce", async () => {
    const fetch = vi.fn(async () => answer({ redirect: "/login?next=x" }));
    const navigate = vi.fn();
    await finishBankCallback("?code=abc&state=s1", {
      getAccessToken: null,
      fetch: fetch as unknown as typeof globalThis.fetch,
      navigate,
      opener: () => null,
    });
    const [, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.headers).toEqual({ Accept: "application/json" });
    expect(navigate).toHaveBeenCalledWith("/login?next=x");
  });

  it("lands on the bank settings when the API call fails", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const navigate = vi.fn();
    await finishBankCallback("?code=abc&state=s1", {
      getAccessToken: async () => "tok",
      fetch: (async () =>
        answer({ error: "x" }, 500)) as unknown as typeof globalThis.fetch,
      navigate,
      opener: () => null,
    });
    expect(navigate).toHaveBeenCalledWith(BANK_CALLBACK_FALLBACK);
  });

  it("hands the outcome to the opener and closes when opened as a popup", async () => {
    const postMessage = vi.fn();
    const close = vi.fn();
    const navigate = vi.fn();
    await finishBankCallback("?code=abc&state=s1", {
      getAccessToken: async () => "tok",
      fetch: (async () =>
        answer({
          redirect: "https://app.example/onboarding?bank=ok",
        })) as unknown as typeof globalThis.fetch,
      navigate,
      close,
      origin: "https://app.example",
      opener: () => ({ closed: false, postMessage }) as unknown as Window,
    });
    expect(postMessage).toHaveBeenCalledWith(
      {
        type: "enable-banking-connected",
        url: "https://app.example/onboarding?bank=ok",
      },
      "https://app.example",
    );
    expect(close).toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });
});
