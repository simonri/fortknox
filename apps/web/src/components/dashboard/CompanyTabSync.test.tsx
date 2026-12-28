// @vitest-environment jsdom
/**
 * The cross-tab company guard as it runs in the page, against the API's own base URL: writes are labelled with the
 * tab's company, refused once another tab has switched, and an answer for another company makes the tab ask the server.
 * The pure rules are lib/company/tab-guard.test.ts.
 */
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import { apiUrl } from "@/lib/api-base-url";
import {
  ACTIVE_COMPANY_HEADER,
  ACTIVE_COMPANY_VERIFY_DELAY_MS,
  encodeStorageValue,
  guardStore,
  TAB_COMPANY_HEADER,
  TAB_SYNC_STORAGE_KEY,
} from "@/lib/company/tab-guard";
import { apiFetch } from "@/lib/extensions/api-fetch";
import sv from "@/messages/sv.json";
import CompanyTabSync from "./CompanyTabSync";

const mocks = vi.hoisted(() => ({ performCompanySwitch: vi.fn() }));
vi.mock("@/lib/company/switch-client", () => ({
  performCompanySwitch: mocks.performCompanySwitch,
}));

const network = vi.fn();
/** What reached the network: each request's URL and the company it was labelled with. */
let sent: { url: string; tab: string | null }[] = [];
/** The company the server has active. */
let active = "c1";
const realFetch = window.fetch;

beforeEach(() => {
  active = "c1";
  sent = [];
  network.mockReset();
  network.mockImplementation(
    async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(input, init);
      sent.push({
        url: request.url,
        tab: request.headers.get(TAB_COMPANY_HEADER),
      });
      return new Response(
        request.url === apiUrl("/company/current")
          ? JSON.stringify({ companyId: active })
          : "{}",
        { headers: { [ACTIVE_COMPANY_HEADER]: active } },
      );
    },
  );
  window.fetch = network as unknown as typeof fetch;
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  window.fetch = realFetch;
});

const company = (id: string, name: string) => ({
  company: { id, name },
  role: "owner",
});

function show(id: string | null = "c1") {
  const value = {
    company: id ? { id, name: "Alfa AB" } : null,
    role: "owner",
    companies: [company("c1", "Alfa AB"), company("c2", "Beta AB")],
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [],
    assistantAvailable: true,
    trialEndsAt: null,
    entitlementState: "paid",
    trialExpiredAt: null,
  } as CompanyContextValue;
  return render(
    <IntlProvider locale="sv" messages={sv}>
      <CompanyProvider value={value}>
        <CompanyTabSync />
      </CompanyProvider>
    </IntlProvider>,
  );
}

const switchElsewhere = (id: string) =>
  act(async () => {
    window.dispatchEvent(
      new StorageEvent("storage", {
        key: TAB_SYNC_STORAGE_KEY,
        newValue: encodeStorageValue(id),
      }),
    );
  });

const sentHeader = () => sent.at(-1)?.tab;

describe("CompanyTabSync", () => {
  it("names the tab's company on requests to the API only, and leaves fetch as it was", async () => {
    const before = window.fetch;
    const { unmount } = show();
    await apiFetch("/invoices", { method: "POST", body: "{}" });
    expect(sentHeader()).toBe("c1");
    await window.fetch("https://example.com/x");
    expect(sentHeader()).toBeNull();
    unmount();
    // Bound, not wrapped: a request goes out unlabelled again.
    await window.fetch(apiUrl("/invoices"));
    expect(sentHeader()).toBeNull();
    expect(before).toBe(network);
    expect(guardStore.tabCompanyId).toBeNull();
  });

  it("blocks the tab and its writes when another tab switches, and reads still go out", async () => {
    show();
    await switchElsewhere("c2");
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog.textContent).toContain("Beta AB");

    network.mockClear();
    const refused = await apiFetch("/invoices", { method: "POST", body: "{}" });
    expect(refused.status).toBe(409);
    expect((await refused.json()).error).toEqual({
      code: "ACTIVE_COMPANY_CHANGED",
      message: "Aktivt företag har bytts i en annan flik.",
      message_en: "The active company was switched in another tab.",
    });
    expect(network).not.toHaveBeenCalled();
    await apiFetch("/invoices");
    expect(network).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /Alfa AB/ }));
    expect(mocks.performCompanySwitch).toHaveBeenCalledWith("c1", {
      destination: "/",
    });
  });

  it("says nothing when the switch was to its own company or was its own", async () => {
    show();
    await switchElsewhere("c1");
    expect(screen.queryByRole("alertdialog")).toBeNull();
    guardStore.selfSwitchTargetId = "c2";
    await switchElsewhere("c2");
    expect(screen.queryByRole("alertdialog")).toBeNull();
  });

  it("asks the server once, after the wait, when an answer names another company", async () => {
    vi.useFakeTimers();
    show();
    active = "c2";
    await apiFetch("/invoices");
    await apiFetch("/customers");
    const asked = () =>
      sent.filter(({ url }) => url === apiUrl("/company/current")).length;
    expect(asked()).toBe(0);
    await act(() =>
      vi.advanceTimersByTimeAsync(ACTIVE_COMPANY_VERIFY_DELAY_MS),
    );
    expect(asked()).toBe(1);
    vi.useRealTimers();
    expect(await screen.findByRole("alertdialog")).toBeTruthy();
  });

  it("checks with the server when the tab comes back into view", async () => {
    show();
    active = "c2";
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await waitFor(() =>
      expect(screen.queryByRole("alertdialog")).not.toBeNull(),
    );
  });

  it("does nothing without a company", () => {
    show(null);
    expect(window.fetch).toBe(network);
  });
});
