// @vitest-environment jsdom
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";

/** Fortknox-only cases (skatteverket.web.01; no Accounted test covers the deep link or the hooks). */

const { apiFetch, toast } = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  toast: vi.fn(),
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/lib/branding/brand-context", () => ({
  useBranding: () => ({ appName: "Fortknox" }),
}));

import { openOmbudDeepLink, useOmbudAppointWithToasts } from "./ombud-appoint";

const BASE = "/extensions/ext/skatteverket/system-connection";
const LINK = "https://www.skatteverket.se/ombud/link";

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const link = () => json({ data: { djuplank: LINK } });
const connection = (lasombud: string) =>
  json({
    data: {
      connection: {
        status: "pending",
        lasombud_status: lasombud,
        moms_ombud_status: "denied",
      },
    },
  });

function fakeTab() {
  return { opener: window as unknown, location: { href: "" }, close: vi.fn() };
}

let tab: ReturnType<typeof fakeTab>;
const onVerified = vi.fn();

const wrapper = ({ children }: { children: ReactNode }) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    {children}
  </IntlProvider>
);
const mount = () =>
  renderHook(() => useOmbudAppointWithToasts(onVerified), { wrapper });

async function comeBack() {
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(0);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  apiFetch.mockReset();
  toast.mockReset();
  onVerified.mockReset();
  tab = fakeTab();
  vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("openOmbudDeepLink", () => {
  it("points the tab it opened before the request at the link, with the opener cut", async () => {
    apiFetch.mockImplementationOnce(async () => {
      expect(window.open).toHaveBeenCalledWith("", "_blank");
      return link();
    });
    expect(await openOmbudDeepLink()).toEqual({
      ok: true,
      alreadyAppointed: false,
    });
    expect(apiFetch).toHaveBeenCalledWith(`${BASE}/deeplink`, {
      method: "POST",
    });
    expect(tab.opener).toBeNull();
    expect(tab.location.href).toBe(LINK);
    expect(tab.close).not.toHaveBeenCalled();
  });

  it("closes the tab when the company already appointed the app", async () => {
    apiFetch.mockResolvedValueOnce(json({ data: { already_appointed: true } }));
    expect(await openOmbudDeepLink()).toEqual({
      ok: true,
      alreadyAppointed: true,
    });
    expect(tab.close).toHaveBeenCalledTimes(1);
  });

  it("closes the tab on a refusal, a missing link and a network failure", async () => {
    apiFetch
      .mockResolvedValueOnce(
        json({ error: "Företaget saknar organisationsnummer." }, 400),
      )
      .mockResolvedValueOnce(json({ data: {} }))
      .mockRejectedValueOnce(new TypeError("Failed to fetch"));
    expect(await openOmbudDeepLink()).toEqual({
      ok: false,
      error: "Företaget saknar organisationsnummer.",
    });
    expect(await openOmbudDeepLink()).toEqual({ ok: false, error: null });
    expect(await openOmbudDeepLink()).toEqual({ ok: false, error: null });
    expect(tab.close).toHaveBeenCalledTimes(3);
  });
});

describe("useOmbudAppointWithToasts", () => {
  it("checks once on the return from signing, and not on a later return", async () => {
    apiFetch
      .mockResolvedValueOnce(link())
      .mockResolvedValueOnce(connection("denied"));
    const { result } = mount();
    await comeBack();
    expect(apiFetch).not.toHaveBeenCalled();

    await act(() => result.current.appoint());
    await comeBack();
    expect(apiFetch).toHaveBeenLastCalledWith(`${BASE}/verify`, {
      method: "POST",
    });
    expect(onVerified).toHaveBeenCalledWith("waiting");
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ title: "Väntar på Skatteverket" }),
    );

    await comeBack();
    expect(apiFetch).toHaveBeenCalledTimes(2);
  });

  it("says granted at once for a company already appointed, with no check", async () => {
    apiFetch.mockResolvedValueOnce(json({ data: { already_appointed: true } }));
    const { result } = mount();
    await act(() => result.current.appoint());
    await comeBack();
    expect(onVerified).toHaveBeenCalledWith("granted");
    expect(toast).toHaveBeenCalledWith({
      title:
        "Klart. Fortknox hämtar nu från Skatteverket utan att du loggar in.",
    });
    expect(apiFetch).toHaveBeenCalledTimes(1);
  });

  it("a link that could not be made is an error toast, not a completed check", async () => {
    apiFetch.mockResolvedValueOnce(json({}, 503));
    const { result } = mount();
    await act(() => result.current.appoint());
    expect(onVerified).not.toHaveBeenCalled();
    expect(toast).toHaveBeenCalledWith({
      title: "Länken till Skatteverket kunde inte skapas",
      description: undefined,
      variant: "destructive",
    });
  });

  it("says it checks again while a paced check waits, and stays checking until the answer", async () => {
    apiFetch
      .mockResolvedValueOnce(link())
      .mockResolvedValueOnce(json({ retry_after_seconds: 40 }, 429))
      .mockResolvedValueOnce(connection("granted"));
    const { result } = mount();
    await act(() => result.current.appoint());
    await comeBack();
    expect(result.current.checking).toBe(true);
    expect(toast).toHaveBeenCalledWith({
      title:
        "Skatteverket fick nyss en fråga om ombudet. Kontrollerar igen om 41 sekunder.",
    });
    await act(() => vi.advanceTimersByTimeAsync(41_000));
    expect(result.current.checking).toBe(false);
    expect(onVerified).toHaveBeenCalledWith("granted");
  });

  it("leaving the page drops the pending wait", async () => {
    apiFetch
      .mockResolvedValueOnce(link())
      .mockResolvedValueOnce(json({ retry_after_seconds: 40 }, 429));
    const { result, unmount } = mount();
    await act(() => result.current.appoint());
    await comeBack();
    unmount();
    await vi.advanceTimersByTimeAsync(120_000);
    expect(apiFetch).toHaveBeenCalledTimes(2);
    expect(onVerified).not.toHaveBeenCalled();
  });
});
