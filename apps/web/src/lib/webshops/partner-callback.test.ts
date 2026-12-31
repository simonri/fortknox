import { afterEach, describe, expect, it, vi } from "vitest";
import {
  finishPartnerCallback,
  type PartnerCallbackPath,
} from "./partner-callback";

function answering(body: unknown, status = 200) {
  return vi.fn(
    async (_url: string, _init: RequestInit) =>
      new Response(JSON.stringify(body), { status }),
  );
}

async function run(
  path: PartnerCallbackPath,
  fetch: ReturnType<typeof answering>,
  signedIn = true,
) {
  const navigate = vi.fn();
  await finishPartnerCallback(path, "?code=abc&state=s1", {
    getAccessToken: signedIn ? async () => "tok" : null,
    fetch: fetch as unknown as typeof globalThis.fetch,
    navigate,
  });
  return navigate;
}

describe("finishPartnerCallback", () => {
  afterEach(() => vi.restoreAllMocks());

  it.each([
    "/extensions/stripe/callback",
    "/extensions/zettle/callback",
    "/extensions/woocommerce/return",
  ] as const)(
    "%s calls the API route of the same path with the bearer, then navigates to its answer",
    async (path) => {
      const fetch = answering({ redirect: "https://app.example/import?ok=1" });
      const navigate = await run(path, fetch);
      const [url, init] = fetch.mock.calls[0]!;
      expect(url.endsWith(`${path}?code=abc&state=s1`)).toBe(true);
      expect(init.headers).toEqual({
        Accept: "application/json",
        Authorization: "Bearer tok",
      });
      expect(navigate).toHaveBeenCalledWith("https://app.example/import?ok=1");
    },
  );

  it("sends no bearer when signed out, so the API answers its login bounce", async () => {
    const fetch = answering({ redirect: "/login?next=x" });
    const navigate = await run("/extensions/zettle/callback", fetch, false);
    expect(fetch.mock.calls[0]![1].headers).toEqual({
      Accept: "application/json",
    });
    expect(navigate).toHaveBeenCalledWith("/login?next=x");
  });

  it.each([
    ["/extensions/stripe/callback", "/import?mode=stripe"],
    ["/extensions/zettle/callback", "/import?mode=zettle"],
    ["/extensions/woocommerce/return", "/import?mode=woocommerce"],
  ] as const)(
    "%s lands on the provider's import page when the API call fails",
    async (path, fallback) => {
      vi.spyOn(console, "error").mockImplementation(() => {});
      for (const fetch of [answering({ error: "x" }, 500), answering({})]) {
        expect(await run(path, fetch)).toHaveBeenCalledWith(fallback);
      }
    },
  );
});
