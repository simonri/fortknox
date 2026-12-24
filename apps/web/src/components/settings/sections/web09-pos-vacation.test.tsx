// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { PosConnectionJson } from "@/components/pos-sales/types";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import type { CompanySettings } from "@/types";
import { PosSalesSettingsContent } from "./PosSalesSettingsContent";
import { VacationLiabilitySettings } from "./VacationLiabilitySettings";

/**
 * Fortknox-only cases (Accounted had no test for these tenancy.web.09 sections): Kassasystem's reads, connect, save
 * and the failed-read states over the API, and Semesterlöneskuld's choice going through its confirm dialog
 * (salary's, whose own cases are in VacationLiabilityConfirmDialog.test.tsx).
 */

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));

// The kit's SettingsSelect is a Radix select, which jsdom cannot open; it is driven as the native select whose props
// it takes.
vi.mock("@/components/settings/SettingsRows", async (importOriginal) => {
  const original =
    await importOriginal<typeof import("@/components/settings/SettingsRows")>();
  return {
    ...original,
    SettingsSelect: ({
      wrapperClassName: _wrapper,
      ...props
    }: React.SelectHTMLAttributes<HTMLSelectElement> & {
      wrapperClassName?: string;
    }) => <select {...props} />,
  };
});

// The account picker is a combobox with its own search; the section only reads its value and onChange.
vi.mock("@/components/bookkeeping/AccountCombobox", () => ({
  default: ({
    value,
    onChange,
    disabled,
  }: {
    value: string;
    onChange: (v: string) => void;
    disabled?: boolean;
  }) => (
    <input
      aria-label="account"
      value={value}
      disabled={disabled}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
}));

const COMPANY: CompanyContextValue = {
  company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
  role: "owner",
  companies: [],
  isTeamMember: false,
  team: null,
  isSandbox: false,
  capabilities: [],
  assistantAvailable: true,
  trialEndsAt: null,
  entitlementState: "paid",
  trialExpiredAt: null,
};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

interface Call {
  method: string;
  path: string;
  body: unknown;
}
const calls: Call[] = [];
let respond: (call: Call) => Response | undefined = () => undefined;
let networkDown = false;

beforeEach(() => {
  calls.length = 0;
  toastMock.mockReset();
  respond = () => undefined;
  networkDown = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = new Request(
        input instanceof Request ? input : String(input),
        init,
      );
      const text = await request.text();
      const call = {
        method: request.method,
        path: new URL(request.url).pathname,
        body: text ? JSON.parse(text) : undefined,
      };
      calls.push(call);
      if (networkDown && call.path.startsWith("/pos-sales"))
        throw new TypeError("Failed to fetch");
      return respond(call) ?? json({ data: null });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function renderNode(
  node: ReactNode,
  company: CompanyContextValue = COMPANY,
) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // SettingsBackLink is a router Link.
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => (
        <QueryClientProvider client={queryClient}>
          <IntlProvider locale="sv" messages={sv} onError={() => {}}>
            <CompanyProvider value={company}>{node}</CompanyProvider>
          </IntlProvider>
        </QueryClientProvider>
      ),
    }),
    history: createMemoryHistory({ initialEntries: ["/settings/pos"] }),
  });
  render(<RouterProvider router={router} />);
  await act(() => router.load());
  await settle();
}

async function settle() {
  for (let i = 0; i < 3; i++) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  }
}

const writes = () =>
  calls
    .filter((c) => c.method !== "GET")
    .map((c) => ({ method: c.method, path: c.path, body: c.body }));

const t = sv.pos_sales;

function connection(): PosConnectionJson {
  return {
    id: "pc1",
    provider: "caspeco",
    provider_name: "Caspeco",
    venue_ref: "v1",
    venue_name: "Krogen",
    status: "active",
    health: "ok",
    health_code: null,
    sync_from: "2026-11-01",
    synced_through: "2026-12-07",
    last_success_at: null,
    next_run_at: "2026-12-09T05:00:00Z",
    resolved_settings: {
      tender_accounts: {
        card: "1686",
        swish: "1686",
        cash: "1910",
        gift_card: null,
        invoice: null,
        prepaid: null,
        other: null,
      },
      revenue_accounts: { "25": "3001", "12": "3002", "6": "3003", "0": null },
      vat_accounts: { "25": "2611", "12": "2621", "6": "2631" },
      tips_account: "2890",
      rounding_account: "3740",
      max_rounding: 1,
    },
    created_at: "2026-11-01T00:00:00Z",
    ended_at: null,
  };
}

describe("PosSalesSettingsContent", () => {
  it("says Connect is not configured when the answer says so, and never reads venues", async () => {
    respond = (call) =>
      call.path === "/pos-sales/connections"
        ? json({ data: { connections: [], available: false } })
        : undefined;
    await renderNode(<PosSalesSettingsContent />);
    expect(screen.getByText(t.unavailable)).toBeTruthy();
    expect(calls.some((c) => c.path === "/pos-sales/venues")).toBe(false);
  });

  it("shows the server's sentence for a 4xx about the company, without a retry", async () => {
    respond = (call) =>
      call.path === "/pos-sales/connections"
        ? json(
            {
              error: {
                code: "FORBIDDEN",
                message: "Du saknar behörighet.",
                message_en: "No access.",
              },
            },
            403,
          )
        : undefined;
    await renderNode(<PosSalesSettingsContent />);
    expect(screen.getByText("Du saknar behörighet.")).toBeTruthy();
    expect(screen.queryByText(t.connections_load_failed)).toBeNull();
    expect(screen.queryByText(t.unavailable)).toBeNull();
  });

  it("shows a retry, not the not-configured text, when the read never answers", async () => {
    networkDown = true;
    await renderNode(<PosSalesSettingsContent />);
    expect(screen.getByText(t.connections_load_failed)).toBeTruthy();
    expect(screen.queryByText(t.unavailable)).toBeNull();
    networkDown = false;
    respond = (call) =>
      call.path === "/pos-sales/connections"
        ? json({ data: { connections: [], available: false } })
        : undefined;
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    await settle();
    expect(screen.getByText(t.unavailable)).toBeTruthy();
  });

  it("connects a matched venue from the chosen date with POST /pos-sales/connections", async () => {
    respond = (call) => {
      if (call.path === "/pos-sales/connections" && call.method === "GET")
        return json({ data: { connections: [], available: true } });
      if (call.path === "/pos-sales/venues")
        return json({
          data: {
            venues: [
              {
                provider: {
                  ref: "caspeco",
                  displayName: "Caspeco",
                  accessRequestSv: null,
                },
                venueRef: "v1",
                name: "Krogen",
                connected: false,
                available: true,
              },
            ],
            providers: [],
            org_number: "556677-8899",
          },
        });
      if (call.path === "/pos-sales/connections") return json({ data: {} });
      return undefined;
    };
    await renderNode(<PosSalesSettingsContent />);
    const date = document.getElementById("pos-sync-from") as HTMLInputElement;
    fireEvent.change(date, { target: { value: "2026-10-01" } });
    fireEvent.click(screen.getByRole("button", { name: t.connect_button }));
    await settle();
    expect(writes()).toEqual([
      {
        method: "POST",
        path: "/pos-sales/connections",
        body: { provider: "caspeco", venue_ref: "v1", sync_from: "2026-10-01" },
      },
    ]);
    expect(toastMock).toHaveBeenCalledWith({
      title: t.connected_toast.replace("{venue}", "Krogen"),
    });
  });

  it("refuses a malformed account before saving, then PATCHes the settings and reloads", async () => {
    respond = (call) => {
      if (call.path === "/pos-sales/connections")
        return json({
          data: { connections: [connection()], available: true },
        });
      if (call.path === "/pos-sales/venues")
        return json({
          data: { venues: [], providers: [], org_number: "556677-8899" },
        });
      if (call.path === "/pos-sales/connections/pc1/settings")
        return json({ data: { reevaluated_days: 2 } });
      return undefined;
    };
    await renderNode(<PosSalesSettingsContent />);
    expect(screen.getByText("Krogen (Caspeco)")).toBeTruthy();
    expect(screen.getByText(/Hämtad till och med/)).toBeTruthy();
    const [card] = screen.getAllByLabelText("account") as HTMLInputElement[];
    expect(card?.value).toBe("1686");

    fireEvent.change(card as HTMLInputElement, { target: { value: "16" } });
    fireEvent.click(screen.getByRole("button", { name: t.save }));
    await settle();
    expect(toastMock).toHaveBeenCalledWith({
      title: t.save_failed,
      description: t.save_invalid_account,
      variant: "destructive",
    });
    expect(writes()).toEqual([]);

    fireEvent.change(card as HTMLInputElement, { target: { value: "1580" } });
    const reads = calls.filter(
      (c) => c.path === "/pos-sales/connections",
    ).length;
    fireEvent.click(screen.getByRole("button", { name: t.save }));
    await settle();
    const patch = writes()[0];
    expect(patch?.method).toBe("PATCH");
    expect(patch?.path).toBe("/pos-sales/connections/pc1/settings");
    const sent = patch?.body as
      | { settings: { tender_accounts: { card: string } } }
      | undefined;
    expect(sent?.settings.tender_accounts.card).toBe("1580");
    expect(toastMock).toHaveBeenLastCalledWith({
      title: "Kontona är sparade. 2 dagar granskades om.",
    });
    expect(
      calls.filter((c) => c.path === "/pos-sales/connections").length,
    ).toBeGreaterThan(reads);
  });
});

describe("VacationLiabilitySettings", () => {
  const ts = sv.settings_salary;
  const settings = {
    salary_vacation_liability_method: "remeasure",
  } as unknown as CompanySettings;

  it("shows the saved method and is read-only for a viewer", async () => {
    await renderNode(
      <VacationLiabilitySettings settings={settings} onSaved={() => {}} />,
      { ...COMPANY, role: "viewer" },
    );
    const select = screen.getByLabelText(
      ts.vacation_liability_label,
    ) as HTMLSelectElement;
    expect(select.value).toBe("remeasure");
    expect(select.disabled).toBe(true);
    expect(
      screen.getByRole("option", { name: ts.vacation_liability_accrual }),
    ).toBeTruthy();
  });

  it("never saves a choice itself: the confirm dialog decides, and closing it restores the saved method", async () => {
    respond = (call) =>
      call.path === "/salary/vacation-liability/method"
        ? json({
            data: {
              preview: { method: "accrual", catch_up: null },
              preview_token: "tok",
            },
          })
        : undefined;
    const onSaved = vi.fn();
    await renderNode(
      <VacationLiabilitySettings settings={settings} onSaved={onSaved} />,
    );
    const select = screen.getByLabelText(
      ts.vacation_liability_label,
    ) as HTMLSelectElement;
    expect(select.disabled).toBe(false);
    fireEvent.change(select, { target: { value: "accrual" } });
    await settle();
    expect(select.value).toBe("accrual");
    expect(screen.getByText(ts.vacation_liability_to_accrual)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: sv.common.cancel }));
    await settle();
    expect(select.value).toBe("remeasure");
    expect(onSaved).not.toHaveBeenCalled();
    expect(writes()).toEqual([
      {
        method: "POST",
        path: "/salary/vacation-liability/method",
        body: { method: "accrual", dry_run: true },
      },
    ]);
  });

  it("saves the choice once the dialog has switched the method", async () => {
    respond = (call) =>
      call.path === "/salary/vacation-liability/method"
        ? json({
            data: {
              preview: { method: "accrual", catch_up: null },
              preview_token: "tok",
            },
          })
        : undefined;
    const onSaved = vi.fn();
    await renderNode(
      <VacationLiabilitySettings settings={settings} onSaved={onSaved} />,
    );
    fireEvent.change(screen.getByLabelText(ts.vacation_liability_label), {
      target: { value: "accrual" },
    });
    await settle();
    fireEvent.click(
      screen.getByRole("button", { name: ts.vacation_liability_switch }),
    );
    await settle();
    expect(writes().at(-1)?.body).toEqual({
      method: "accrual",
      preview_token: "tok",
    });
    expect(onSaved).toHaveBeenCalledWith({
      salary_vacation_liability_method: "accrual",
    });
  });
});
