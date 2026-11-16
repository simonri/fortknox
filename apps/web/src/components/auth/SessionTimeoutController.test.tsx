// @vitest-environment jsdom
/**
 * SessionTimeoutController (auth.web.02) against a mocked heartbeat: Accounted had no test for the component. These
 * pin the Fortknox wiring: the heartbeat through the API client, an expired answer ending the Auth0 session with the
 * /login?reason=&method=&next= return, and the warning modal's copy from the catalogue.
 */
import { act, cleanup, render, screen } from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  logout: vi.fn(),
}));

vi.mock("@/lib/client", () => ({
  client: { get: mocks.get, post: mocks.post },
}));
vi.mock("@/providers/auth", () => ({
  useAuth: () => ({ logout: mocks.logout }),
}));

import { SessionTimeoutController } from "./SessionTimeoutController";

function renderController() {
  return render(
    <IntlProvider locale="sv" messages={sv}>
      <SessionTimeoutController />
    </IntlProvider>,
  );
}

const flush = () => act(() => new Promise((resolve) => setTimeout(resolve, 0)));

beforeEach(() => {
  vi.clearAllMocks();
  window.history.replaceState(null, "", "/invoices?status=draft");
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("SessionTimeoutController", () => {
  it("reads the state from GET /auth/heartbeat without caching", async () => {
    mocks.get.mockResolvedValue({
      data: { data: { enabled: false } },
      response: new Response(null, { status: 200 }),
    });
    renderController();
    await flush();
    expect(mocks.get).toHaveBeenCalledWith({
      url: "/auth/heartbeat",
      cache: "no-store",
    });
    expect(mocks.logout).not.toHaveBeenCalled();
  });

  it("ends the session to /login with the body's reason on an expired heartbeat", async () => {
    mocks.get.mockResolvedValue({
      error: { error: { code: "SESSION_EXPIRED", reason: "idle" } },
      response: new Response(null, { status: 401 }),
    });
    renderController();
    await flush();
    expect(mocks.logout).toHaveBeenCalledTimes(1);
    const returnTo = new URL(mocks.logout.mock.calls[0][0].returnTo);
    expect(returnTo.pathname).toBe("/login");
    expect(returnTo.searchParams.get("reason")).toBe("idle");
    expect(returnTo.searchParams.get("method")).toBe("password");
    expect(returnTo.searchParams.get("next")).toBe("/invoices?status=draft");
  });

  it("warns before the idle deadline with the catalogue copy", async () => {
    const now = Date.now();
    mocks.get.mockResolvedValue({
      data: {
        data: {
          enabled: true,
          idleTimeoutMs: 90_000,
          absoluteTimeoutMs: 0,
          warningMs: 60_000,
          serverNow: now,
          startedAt: now - 120_000,
          lastActivityAt: now - 60_000,
          method: "bankid",
        },
      },
      response: new Response(null, { status: 200 }),
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderController();
    await flush();
    await act(async () => {
      vi.advanceTimersByTime(1_000);
    });
    expect(await screen.findByText("Du loggas snart ut")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Fortsätt" })).toBeTruthy();
    expect(mocks.logout).not.toHaveBeenCalled();
  });
});
