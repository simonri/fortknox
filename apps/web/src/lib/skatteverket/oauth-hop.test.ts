// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  finishSkvConnect,
  SKV_CONNECT_FAILED,
  type SkvHopDeps,
  skvAuthorizeUrl,
  startSkvConnect,
} from "./oauth-hop";

/** Fortknox-only cases: Accounted's two routes were same-origin and needed no browser half. */

function hop(body: unknown, status = 200, signedIn = true) {
  const fetch = vi.fn(
    async () => new Response(JSON.stringify(body), { status }),
  );
  const navigate = vi.fn();
  const deps: SkvHopDeps = {
    getAccessToken: signedIn ? async () => "tok" : null,
    fetch: fetch as unknown as typeof globalThis.fetch,
    navigate,
    opener: () => null,
  };
  const call = () => fetch.mock.calls[0] as unknown as [string, RequestInit];
  return { deps, fetch, navigate, call };
}

function withOpener(deps: SkvHopDeps) {
  const postMessage = vi.fn();
  const close = vi.fn();
  return {
    deps: { ...deps, opener: () => ({ postMessage }), close },
    postMessage,
    close,
  };
}

afterEach(() => vi.restoreAllMocks());

describe("skvAuthorizeUrl", () => {
  it("is the web app's own page, never the API's origin", () => {
    expect(skvAuthorizeUrl("/salary/runs/1?tab=agi")).toBe(
      "/extensions/ext/skatteverket/authorize?return_to=%2Fsalary%2Fruns%2F1%3Ftab%3Dagi",
    );
    expect(skvAuthorizeUrl("")).toBe("/extensions/ext/skatteverket/authorize");
  });
});

describe("startSkvConnect", () => {
  it("asks the API with the bearer and sends the browser to Skatteverket", async () => {
    const { deps, navigate, call } = hop({
      redirect: "https://skv.test/login",
    });
    expect(
      await startSkvConnect("?return_to=%2F&company_id=c1", deps),
    ).toBeNull();
    const [url, init] = call();
    expect(url).toMatch(
      /\/extensions\/ext\/skatteverket\/authorize\?return_to=%2F&company_id=c1$/,
    );
    expect(init.headers).toEqual({
      Accept: "application/json",
      Authorization: "Bearer tok",
    });
    expect(navigate).toHaveBeenCalledWith("https://skv.test/login");
  });

  it("signs in first and comes back to the same link", async () => {
    const { deps, fetch, navigate } = hop({}, 200, false);
    await startSkvConnect("?company_id=c1", deps);
    expect(fetch).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledWith(
      `/login?next=${encodeURIComponent("/extensions/ext/skatteverket/authorize?company_id=c1")}`,
    );
  });

  it("shows the API's refusal", async () => {
    const message = "Behörighetskontroll misslyckades.";
    const { deps, navigate } = hop({ error: message }, 500);
    expect(await startSkvConnect("", deps)).toEqual({
      title: "Anslutningen misslyckades",
      message,
    });
    expect(navigate).not.toHaveBeenCalled();
  });
});

describe("finishSkvConnect", () => {
  const success = {
    outcome: "success",
    origin: "https://app.example",
    fallback: "/settings/skatteverket?skv_connected=true",
    close: true,
  };

  it("tells the opener on the flow's origin and closes", async () => {
    const { deps, navigate, call } = hop(success);
    const popup = withOpener(deps);
    const page = await finishSkvConnect("?code=a&state=s", popup.deps);
    expect(call()[0]).toMatch(
      /\/extensions\/ext\/skatteverket\/callback\?code=a&state=s$/,
    );
    expect(popup.postMessage).toHaveBeenCalledWith(
      { type: "skatteverket-oauth-success" },
      "https://app.example",
    );
    expect(popup.close).toHaveBeenCalled();
    expect(navigate).not.toHaveBeenCalled();
    expect(page?.title).toBe("Anslutningen lyckades");
  });

  it("without an opener moves on to where the flow started", async () => {
    const { deps, navigate } = hop(success);
    await finishSkvConnect("?code=a&state=s", deps);
    expect(navigate).toHaveBeenCalledWith(
      "https://app.example/settings/skatteverket?skv_connected=true",
    );
  });

  it("keeps the tab open with the reason when the connect failed", async () => {
    const { deps } = hop({
      ...success,
      outcome: "error",
      reason: "Nej.",
      close: false,
    });
    const popup = withOpener(deps);
    const page = await finishSkvConnect("?error=x&state=s", popup.deps);
    expect(popup.postMessage).toHaveBeenCalledWith(
      { type: "skatteverket-oauth-error", reason: "Nej." },
      "https://app.example",
    );
    expect(popup.close).not.toHaveBeenCalled();
    expect(page).toEqual({
      title: "Anslutningen misslyckades",
      message: "Nej.",
    });
  });

  it("follows a redirect to the flow's own host or to login, telling no opener", async () => {
    const redirect =
      "https://byra.example/extensions/ext/skatteverket/callback?handoff=h";
    const { deps, navigate } = hop({ redirect });
    const popup = withOpener(deps);
    expect(await finishSkvConnect("?code=a&state=s", popup.deps)).toBeNull();
    expect(navigate).toHaveBeenCalledWith(redirect);
    expect(popup.postMessage).not.toHaveBeenCalled();
  });

  it("reports a call that failed instead of leaving the opener waiting", async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const { deps, navigate } = hop({ error: "x" }, 500);
    const popup = withOpener(deps);
    const page = await finishSkvConnect("?code=a&state=s", popup.deps);
    expect(popup.postMessage).toHaveBeenCalledWith(
      { type: "skatteverket-oauth-error", reason: SKV_CONNECT_FAILED },
      window.location.origin,
    );
    expect(page?.message).toBe(SKV_CONNECT_FAILED);
    expect(navigate).not.toHaveBeenCalled();
  });
});
