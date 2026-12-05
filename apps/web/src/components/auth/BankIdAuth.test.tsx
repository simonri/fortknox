// @vitest-environment jsdom
/**
 * BankIdAuth (auth.web.02): Accounted had no component test. These pin the Fortknox transport (the TIC routes on
 * the API's origin with credentials, so the API's HttpOnly flow cookie travels) and the mount probe's wire.
 */
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiUrl } from "@/lib/api-base-url";
import sv from "@/messages/sv.json";
import { BankIdAuth, bankIdFetch } from "./BankIdAuth";

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("bankIdFetch", () => {
  it("calls the TIC route on the API with credentials", async () => {
    fetchMock.mockResolvedValue(new Response("{}"));
    await bankIdFetch("/start", { method: "POST" });
    expect(fetchMock).toHaveBeenCalledWith(
      apiUrl("/extensions/ext/tic/bankid/start"),
      { method: "POST", credentials: "include" },
    );
  });
});

describe("BankIdAuth", () => {
  it("probes for a live flow on mount and keeps the start button when there is none", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ error: "no_session" }), { status: 404 }),
    );
    render(
      <IntlProvider locale="sv" messages={sv}>
        <BankIdAuth mode="login" onComplete={() => {}} />
      </IntlProvider>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(apiUrl("/extensions/ext/tic/bankid/poll"));
    expect(init).toMatchObject({
      method: "POST",
      credentials: "include",
      body: JSON.stringify({ mode: "login", probe: true }),
    });
    expect(
      screen.getByRole("button", { name: /Logga in med BankID/ }),
    ).toBeTruthy();
  });

  it("offers to resume a live flow without naming its holder", async () => {
    fetchMock.mockResolvedValue(
      new Response(
        JSON.stringify({ data: { status: "pending", flowId: "flow-1" } }),
        { status: 200 },
      ),
    );
    render(
      <IntlProvider locale="sv" messages={sv}>
        <BankIdAuth mode="signup" onComplete={() => {}} />
      </IntlProvider>,
    );
    expect(await screen.findByText("BankID-identifiering pågår")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Fortsätt/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Starta om" })).toBeTruthy();
  });

  it("on a phone, offers a link to the BankID app instead of navigating on its own (f55bc8614)", async () => {
    const ua = vi.spyOn(window.navigator, "userAgent", "get");
    ua.mockReturnValue(
      "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148",
    );
    fetchMock.mockImplementation(async (url: string) => {
      if (url.endsWith("/start"))
        return new Response(
          JSON.stringify({
            data: {
              flowId: "flow-1",
              autoStartToken: "auto-1",
              qrStartToken: "qr-1",
              qrStartSecret: "secret-1",
            },
          }),
          { status: 200 },
        );
      return new Response(JSON.stringify({ error: "no_session" }), {
        status: 404,
      });
    });
    const before = window.location.href;
    render(
      <IntlProvider locale="sv" messages={sv}>
        <BankIdAuth mode="link" onComplete={() => {}} />
      </IntlProvider>,
    );
    screen.getByRole("button", { name: /Koppla BankID/ }).click();
    const link = await screen.findByRole("link", {
      name: /Öppna BankID-appen/,
    });
    expect(link.getAttribute("href")).toContain("autostarttoken=auto-1");
    expect(window.location.href).toBe(before);
    ua.mockRestore();
  });

  it("never probes in link mode", async () => {
    render(
      <IntlProvider locale="sv" messages={sv}>
        <BankIdAuth mode="link" onComplete={() => {}} />
      </IntlProvider>,
    );
    expect(screen.getByRole("button", { name: /Koppla BankID/ })).toBeTruthy();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
