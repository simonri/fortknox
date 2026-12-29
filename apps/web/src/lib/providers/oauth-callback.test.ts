import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  finishProviderCallback,
  type ProviderOAuthOutcome,
} from "./oauth-callback";

const ORIGIN = "https://app.example";
const SUCCESS: ProviderOAuthOutcome = {
  title: "Anslutningen lyckades",
  note: "Du kan stänga det här fönstret.",
  message: null,
  post: { type: "arcim-oauth-success", consentId: "c1" },
  targetOrigin: ORIGIN,
  fallbackUrl: `${ORIGIN}/import?migration=connected&consentId=c1`,
  close: true,
};
const REFUSED: ProviderOAuthOutcome = {
  ...SUCCESS,
  title: "Anslutningen misslyckades",
  message: "Nej",
  post: { type: "arcim-oauth-error", reason: "Nej", cancelled: false },
  close: false,
};

const navigate = vi.fn();
const close = vi.fn();
const postMessage = vi.fn();

function run(
  body: unknown,
  { status = 200, popup = true, signedIn = true } = {},
) {
  const fetch = vi.fn(
    async () => new Response(JSON.stringify(body), { status }),
  );
  const result = finishProviderCallback("?code=abc&state=s1", {
    getAccessToken: signedIn ? async () => "tok" : null,
    fetch: fetch as unknown as typeof globalThis.fetch,
    navigate,
    close,
    origin: ORIGIN,
    opener: () => (popup ? ({ postMessage } as unknown as Window) : null),
  });
  return { fetch, result };
}

describe("finishProviderCallback", () => {
  beforeEach(() => vi.clearAllMocks());

  it("calls the API route of the same path with the bearer and JSON accept", async () => {
    const { fetch, result } = run({ outcome: SUCCESS });
    await result;
    const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(
      url.endsWith(
        "/extensions/ext/arcim-migration/callback?code=abc&state=s1",
      ),
    ).toBe(true);
    expect(init.headers).toEqual({
      Accept: "application/json",
      Authorization: "Bearer tok",
    });
  });

  it("sends no bearer when signed out, so the API answers the missing session", async () => {
    const { fetch, result } = run({ outcome: REFUSED }, { signedIn: false });
    await result;
    const [, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.headers).toEqual({ Accept: "application/json" });
  });

  it("hands a success to the opener, only at the origin the API names, and closes", async () => {
    expect(await run({ outcome: SUCCESS }).result).toEqual(SUCCESS);
    expect(postMessage).toHaveBeenCalledWith(SUCCESS.post, ORIGIN);
    expect(close).toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("keeps the popup open on a failure, so the reason can be read there", async () => {
    expect(await run({ outcome: REFUSED }).result).toEqual(REFUSED);
    expect(postMessage).toHaveBeenCalledWith(REFUSED.post, ORIGIN);
    expect(close).not.toHaveBeenCalled();
  });

  it("navigates a tab without an opener to the import page", async () => {
    expect(await run({ outcome: SUCCESS }, { popup: false }).result).toBeNull();
    expect(navigate).toHaveBeenCalledWith(SUCCESS.fallbackUrl);
    expect(postMessage).not.toHaveBeenCalled();
  });

  it("follows the hand-off to the origin the connection started on", async () => {
    const redirect =
      "https://firm.example/extensions/ext/arcim-migration/callback?handoff=h1";
    expect(await run({ redirect }).result).toBeNull();
    expect(navigate).toHaveBeenCalledWith(redirect);
    expect(postMessage).not.toHaveBeenCalled();
  });

  it.each([
    [{ error: "x" }, 500],
    [{}, 200],
  ])("reports a failed hop %j as a failed connection", async (body, status) => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const outcome = await run(body, { status }).result;
    expect(outcome?.title).toBe("Anslutningen misslyckades");
    expect(postMessage).toHaveBeenCalledWith(
      expect.objectContaining({ type: "arcim-oauth-error" }),
      ORIGIN,
    );
    expect(close).not.toHaveBeenCalled();
  });
});
