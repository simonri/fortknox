// @vitest-environment jsdom

import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode, SelectHTMLAttributes } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";

// integrations_core.web.05: TicWorkspace, MailConnectionsPanel, WhatsAppLinkPanel, PushNotificationsWorkspace and
// the settings-panel registry. Accounted had no tests of them (0/0). These pin the TS behavior the port keeps (the
// TIC pre-v2 blob refetch, the error-envelope toast, the WhatsApp link flows) and what the port changed (requests
// through apiFetch without /api, the mail group gated by the catalog, which loads where Accounted's set was a
// build-time constant). SettingsRows (tenancy) is a throwing stub, mocked here as plain markup.

const apiFetchMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: apiFetchMock }));

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));

vi.mock("@tanstack/react-router", () => ({
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));

vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({
    company: { id: "co-1", name: "Alfa AB" },
    companies: [
      { company: { id: "co-1", name: "Alfa AB" }, role: "owner" },
      { company: { id: "co-2", name: "Beta AB" }, role: "owner" },
    ],
  }),
  useCapability: () => true,
}));

const settingsState = vi.hoisted(() => ({
  settings: { org_number: "5560000001" } as Record<string, unknown> | null,
  error: false,
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({
    settings: settingsState.settings,
    isLoading: false,
    error: settingsState.error,
    updateSettings: () => {},
    refetch: async () => {},
  }),
}));

vi.mock("@/components/settings/SettingsRows", () => ({
  SettingsGroup: ({
    label,
    children,
  }: {
    label?: ReactNode;
    children: ReactNode;
  }) => (
    <section>
      <h4>{label}</h4>
      {children}
    </section>
  ),
  SettingsRow: ({
    label,
    children,
  }: {
    label: ReactNode;
    children: ReactNode;
  }) => (
    <div data-testid="settings-row">
      <span>{label}</span>
      {children}
    </div>
  ),
  SettingsRowEnd: ({ children }: { children: ReactNode }) => (
    <div>{children}</div>
  ),
  SettingsRowNote: ({ children }: { children: ReactNode }) => (
    <span>{children}</span>
  ),
  SettingsSelect: (props: SelectHTMLAttributes<HTMLSelectElement>) => (
    <select {...props} />
  ),
}));

// The catalog: `pending` holds GET /extensions/catalog unanswered.
const catalogState = vi.hoisted(() => ({
  slugs: [] as string[],
  pending: false,
}));
vi.mock("@/lib/extensions/catalog", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/lib/extensions/catalog")>();
  return {
    ...actual,
    extensionCatalogQuery: () => ({
      queryKey: ["extension-catalog"],
      queryFn: () =>
        catalogState.pending
          ? new Promise(() => {})
          : Promise.resolve({
              sectors: [
                {
                  slug: "general",
                  extensions: catalogState.slugs.map((slug) => ({ slug })),
                },
              ],
              workspaces: [],
              appName: "Fortknox",
            }),
    }),
  };
});

const { default: TicWorkspace } = await import("./TicWorkspace");
const { MailConnectionsPanel } = await import("./MailConnectionsPanel");
const { WhatsAppLinkPanel } = await import("./WhatsAppLinkPanel");
const { default: PushNotificationsWorkspace } = await import(
  "./PushNotificationsWorkspace"
);
const { getSettingsPanel } = await import(
  "@/lib/extensions/settings-panel-registry"
);

function wrap(node: ReactNode) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return (
    <QueryClientProvider client={queryClient}>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <TooltipProvider>{node}</TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>
  );
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

type Call = { path: string; init?: { method?: string; body?: string } };
function calls(): Call[] {
  return apiFetchMock.mock.calls.map(([path, init]) => ({ path, init }));
}

beforeEach(() => {
  apiFetchMock.mockReset();
  toastMock.mockReset();
  settingsState.settings = { org_number: "5560000001" };
  settingsState.error = false;
  catalogState.slugs = [];
  catalogState.pending = false;
});
afterEach(() => cleanup());

// ── TicWorkspace ──────────────────────────────────────────────

const WS_PROPS = { userId: "u-1" };

function ticProfile(over: Record<string, unknown> = {}) {
  return {
    companyId: 1,
    orgNumber: "556000-0001",
    companyName: "Alfa AB",
    legalEntityType: "Aktiebolag",
    registrationDate: 0,
    activityStatus: "active",
    purpose: null,
    address: null,
    registration: { fTax: true, vat: true, payroll: false },
    sector: null,
    employeeRange: null,
    turnoverRange: null,
    email: null,
    phone: null,
    sniCodes: [],
    bankAccounts: [],
    beneficialOwners: [],
    financials: null,
    financialReports: [],
    fiscalYear: null,
    fiscalYearHistory: [],
    signatory: [],
    board: null,
    representatives: [],
    payrolls: [],
    statuses: [],
    fetchedAt: new Date().toISOString(),
    ...over,
  };
}

/** Routes the extension-data reads and writes and the profile lookup. */
function ticRoutes(cached: unknown, profile: Response | (() => Response)) {
  apiFetchMock.mockImplementation(
    async (path: string, init?: { method?: string; body?: string }) => {
      if (path === "/extensions/general/tic/data" && !init?.method) {
        return json({
          data: cached
            ? [
                {
                  id: "d-1",
                  key: "company_profile",
                  value: cached,
                  created_at: "",
                  updated_at: "",
                },
              ]
            : [],
        });
      }
      if (path === "/extensions/general/tic/data" && init?.method === "POST") {
        const { key, value } = JSON.parse(init.body ?? "{}");
        return json({ data: { id: "d-1", key, value } });
      }
      if (path.startsWith("/extensions/ext/tic/profile")) {
        return typeof profile === "function" ? profile() : profile.clone();
      }
      throw new Error(`unexpected ${path}`);
    },
  );
}

describe("TicWorkspace", () => {
  it("renders a cached v2 profile without asking TIC again", async () => {
    ticRoutes(ticProfile(), json({}, 500));
    render(wrap(<TicWorkspace {...WS_PROPS} />));
    expect(await screen.findByText("Alfa AB")).toBeTruthy();
    expect(screen.getByText("F-skatt · Moms")).toBeTruthy();
    expect(calls().some((c) => c.path.includes("/ext/tic/profile"))).toBe(
      false,
    );
  });

  it("refetches over a pre-v2 cached blob (no statuses key), through apiFetch without /api, and saves it", async () => {
    const { statuses: _drop, ...preV2 } = ticProfile({
      companyName: "Gammal AB",
    });
    ticRoutes(
      preV2,
      json({
        data: ticProfile({
          companyName: "Ny AB",
          statuses: [
            {
              code: "AB",
              description: "Aktiv",
              color: "red",
              statusDate: "2024-01-02T00:00:00Z",
              isCeased: false,
            },
          ],
        }),
      }),
    );
    render(wrap(<TicWorkspace {...WS_PROPS} />));
    expect(await screen.findByText("Ny AB")).toBeTruthy();
    expect(screen.queryByText("Gammal AB")).toBeNull();
    expect(screen.getByText("Status")).toBeTruthy();
    expect(screen.getByText("2024-01-02")).toBeTruthy();
    const lookup = calls().find((c) => c.path.includes("/ext/tic/profile"));
    expect(lookup?.path).toBe(
      "/extensions/ext/tic/profile?org_number=5560000001",
    );
    await waitFor(() =>
      expect(
        calls().some(
          (c) =>
            c.path === "/extensions/general/tic/data" &&
            c.init?.method === "POST",
        ),
      ).toBe(true),
    );
  });

  it("asks for an org number, linking to /settings, when the company has none", async () => {
    settingsState.settings = { org_number: null };
    ticRoutes(null, json({}, 500));
    render(wrap(<TicWorkspace {...WS_PROPS} />));
    expect(await screen.findByText("Inget organisationsnummer")).toBeTruthy();
    expect(
      screen.getByRole("link", { name: sv.tic_workspace.go_to_settings }),
    ).toHaveProperty("href", expect.stringMatching(/\/settings$/));
    expect(calls().some((c) => c.path.includes("/ext/tic/profile"))).toBe(
      false,
    );
  });

  it("toasts the error envelope's message, not the object, and offers a retry", async () => {
    ticRoutes(
      null,
      json(
        {
          error: {
            code: "TIC_UNAVAILABLE",
            message: "TIC svarar inte just nu.",
          },
        },
        502,
      ),
    );
    render(wrap(<TicWorkspace {...WS_PROPS} />));
    expect(
      await screen.findByText("Kunde inte hämta företagsprofil"),
    ).toBeTruthy();
    expect(toastMock).toHaveBeenCalledTimes(1);
    const title = toastMock.mock.calls[0][0].title;
    expect(typeof title).toBe("string");
    expect(title).not.toBe(sv.tic_workspace.toast_profile_failed);
    expect(toastMock.mock.calls[0][0].variant).toBe("destructive");
    expect(
      screen.getByRole("button", { name: sv.tic_workspace.retry }),
    ).toBeTruthy();
  });

  it("falls back to toast_profile_failed for a body without an error", async () => {
    ticRoutes(null, () => new Response("nope", { status: 500 }));
    render(wrap(<TicWorkspace {...WS_PROPS} />));
    await screen.findByText("Kunde inte hämta företagsprofil");
    expect(toastMock.mock.calls[0][0].title).toBe(
      sv.tic_workspace.toast_profile_failed,
    );
  });

  it("toasts toast_settings_failed when the settings read settled without a row", async () => {
    settingsState.settings = null;
    settingsState.error = true;
    ticRoutes(null, json({}, 500));
    render(wrap(<TicWorkspace {...WS_PROPS} />));
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith({
        title: sv.tic_workspace.toast_settings_failed,
        variant: "destructive",
      }),
    );
  });
});

// ── MailConnectionsPanel ──────────────────────────────────────

function mailRoutes(connections: unknown[] | Response) {
  apiFetchMock.mockImplementation(async (path: string) => {
    if (path === "/extensions/ext/mail/connections") {
      return connections instanceof Response
        ? connections.clone()
        : json({
            data: { connections, configured: true, connectEnabled: true },
          });
    }
    throw new Error(`unexpected ${path}`);
  });
}

describe("MailConnectionsPanel", () => {
  it("shows the loading row, not 'not configured', while the catalog is unanswered", async () => {
    catalogState.pending = true;
    mailRoutes([]);
    const { container } = render(wrap(<MailConnectionsPanel notice={null} />));
    await new Promise((r) => setTimeout(r, 20));
    expect(container.querySelector('[aria-busy="true"]')).toBeTruthy();
    expect(screen.queryByText(sv.mail.not_configured)).toBeNull();
    expect(apiFetchMock).not.toHaveBeenCalled();
  });

  it("says not configured, and asks no route, when the catalog has no mail extension", async () => {
    catalogState.slugs = ["invoice-inbox"];
    mailRoutes([]);
    render(wrap(<MailConnectionsPanel notice={null} />));
    expect(await screen.findByText(sv.mail.not_configured)).toBeTruthy();
    expect(apiFetchMock).not.toHaveBeenCalled();
  });

  it("lists the mailboxes once the catalog lists mail, without flashing the load failure", async () => {
    catalogState.slugs = ["mail"];
    let answer: (r: Response) => void = () => {};
    apiFetchMock.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          answer = resolve;
        }),
    );
    const { container } = render(wrap(<MailConnectionsPanel notice={null} />));
    await waitFor(() => expect(apiFetchMock).toHaveBeenCalled());
    expect(screen.queryByText(sv.mail.load_failed)).toBeNull();
    expect(container.querySelector('[aria-busy="true"]')).toBeTruthy();
    answer(
      json({
        data: {
          connections: [
            {
              id: "m-1",
              provider: "gmail",
              emailAddress: "kvitton@alfa.se",
              status: "active",
              lastSearchedAt: null,
            },
          ],
          configured: true,
          connectEnabled: true,
        },
      }),
    );
    expect(await screen.findByText("kvitton@alfa.se")).toBeTruthy();
    expect(screen.getByText(sv.mail.never_searched)).toBeTruthy();
    expect(apiFetchMock.mock.calls[0][0]).toBe(
      "/extensions/ext/mail/connections",
    );
  });

  it("says it could not read the mailboxes when the read fails", async () => {
    catalogState.slugs = ["mail"];
    mailRoutes(json({}, 500));
    render(wrap(<MailConnectionsPanel notice={null} />));
    expect(await screen.findByText(sv.mail.load_failed)).toBeTruthy();
  });
});

// ── WhatsAppLinkPanel ─────────────────────────────────────────

const WA = "/extensions/ext/whatsapp-inbox";

describe("WhatsAppLinkPanel", () => {
  it("mints a code and shows it with the wa.me link and the countdown", async () => {
    apiFetchMock.mockImplementation(async (path: string) => {
      if (path === `${WA}/link`) return json({ data: { linked: false } });
      if (path === `${WA}/link/start`)
        return json({
          data: {
            code: "ABC123",
            expiresAt: new Date(Date.now() + 9.5 * 60_000).toISOString(),
            waLink: "https://wa.me/46700000000?text=ABC123",
          },
        });
      throw new Error(`unexpected ${path}`);
    });
    render(wrap(<WhatsAppLinkPanel />));
    fireEvent.click(
      await screen.findByRole("button", {
        name: sv.settings_whatsapp.connect_button,
      }),
    );
    expect(await screen.findByText("ABC123")).toBeTruthy();
    expect(
      screen
        .getByRole("link", {
          name: new RegExp(sv.settings_whatsapp.open_whatsapp),
        })
        .getAttribute("href"),
    ).toBe("https://wa.me/46700000000?text=ABC123");
    expect(await screen.findByText("Koden gäller i 10 min till.")).toBeTruthy();
    expect(calls().find((c) => c.path === `${WA}/link/start`)?.init).toEqual({
      method: "POST",
    });
  });

  it("toasts mint_failed when the code cannot be minted", async () => {
    apiFetchMock.mockImplementation(async (path: string) =>
      path === `${WA}/link` ? json({ data: { linked: false } }) : json({}, 500),
    );
    render(wrap(<WhatsAppLinkPanel />));
    fireEvent.click(
      await screen.findByRole("button", {
        name: sv.settings_whatsapp.connect_button,
      }),
    );
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith({
        title: sv.settings_whatsapp.mint_failed,
        variant: "destructive",
      }),
    );
  });

  it("shows a linked number with the health line, the last event and the company select, and saves the default company", async () => {
    apiFetchMock.mockImplementation(async (path: string) => {
      if (path === `${WA}/link`)
        return json({
          data: {
            linked: true,
            phoneMasked: "+46 70 *** ** 12",
            defaultCompanyId: null,
            lastInboundAt: "2026-03-04T09:05:00Z",
            lastInboundEvent: "filed",
            health: { outboundFailed7d: 1, parkedInbound7d: 2 },
          },
        });
      if (path === `${WA}/link/default-company`) return json({ data: {} });
      throw new Error(`unexpected ${path}`);
    });
    render(wrap(<WhatsAppLinkPanel />));
    expect(await screen.findByText("+46 70 *** ** 12")).toBeTruthy();
    expect(screen.getByText(/3 meddelanden kunde inte levereras/)).toBeTruthy();
    expect(
      screen.getByText(new RegExp(sv.settings_whatsapp.last_event_filed)),
    ).toBeTruthy();
    const select = screen.getByLabelText(
      sv.settings_whatsapp.default_company_label,
    ) as HTMLSelectElement;
    expect(Array.from(select.options).map((o) => o.textContent)).toEqual([
      sv.settings_whatsapp.default_company_none,
      "Alfa AB",
      "Beta AB",
    ]);
    fireEvent.change(select, { target: { value: "co-2" } });
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith({
        title: sv.settings_whatsapp.default_company_saved,
      }),
    );
    const save = calls().find((c) => c.path === `${WA}/link/default-company`);
    expect(JSON.parse(save?.init?.body ?? "")).toEqual({ companyId: "co-2" });
  });

  it("revokes the link after the confirm and returns to the unlinked view", async () => {
    apiFetchMock.mockImplementation(async (path: string) => {
      if (path === `${WA}/link`)
        return json({
          data: { linked: true, phoneMasked: "+46 70 *** ** 12" },
        });
      if (path === `${WA}/link/revoke`) return json({ data: {} });
      throw new Error(`unexpected ${path}`);
    });
    render(wrap(<WhatsAppLinkPanel />));
    fireEvent.click(
      await screen.findByRole("button", {
        name: sv.settings_whatsapp.revoke_button,
      }),
    );
    expect(
      await screen.findByText(sv.settings_whatsapp.revoke_confirm),
    ).toBeTruthy();
    const confirmButtons = screen.getAllByRole("button", {
      name: sv.settings_whatsapp.revoke_button,
    });
    fireEvent.click(confirmButtons[confirmButtons.length - 1]);
    expect(
      await screen.findByRole("button", {
        name: sv.settings_whatsapp.connect_button,
      }),
    ).toBeTruthy();
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.settings_whatsapp.revoked_toast,
    });
  });

  it("unmutes a muted chat and reads the link again", async () => {
    let muted = true;
    apiFetchMock.mockImplementation(async (path: string) => {
      if (path === `${WA}/link`)
        return json({
          data: { linked: true, phoneMasked: "+46 70 *** ** 12", muted },
        });
      if (path === `${WA}/link/unmute`) {
        muted = false;
        return json({ data: {} });
      }
      throw new Error(`unexpected ${path}`);
    });
    render(wrap(<WhatsAppLinkPanel />));
    fireEvent.click(
      await screen.findByRole("button", {
        name: sv.settings_whatsapp.unmute_button,
      }),
    );
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith({
        title: sv.settings_whatsapp.unmuted_toast,
      }),
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("button", {
          name: sv.settings_whatsapp.unmute_button,
        }),
      ).toBeNull(),
    );
    expect(calls().filter((c) => c.path === `${WA}/link`)).toHaveLength(2);
  });

  it("offers a retry when the link status cannot be read", async () => {
    let fail = true;
    apiFetchMock.mockImplementation(async () =>
      fail ? json({}, 500) : json({ data: { linked: false } }),
    );
    render(wrap(<WhatsAppLinkPanel />));
    expect(
      await screen.findByText(new RegExp(sv.settings_whatsapp.load_failed)),
    ).toBeTruthy();
    fail = false;
    fireEvent.click(
      screen.getByRole("button", { name: sv.settings_whatsapp.retry }),
    );
    expect(
      await screen.findByRole("button", {
        name: sv.settings_whatsapp.connect_button,
      }),
    ).toBeTruthy();
  });
});

// ── PushNotificationsWorkspace and the settings-panel registry ─

describe("PushNotificationsWorkspace", () => {
  it("renders Accounted's empty state copy", () => {
    render(<PushNotificationsWorkspace {...WS_PROPS} />);
    expect(screen.getByText("Push-notiser")).toBeTruthy();
    expect(
      screen.getByText(
        "Konfigurera push-notiser under Inställningar. Notiser skickas automatiskt vid viktiga händelser.",
      ),
    ).toBeTruthy();
  });
});

describe("getSettingsPanel", () => {
  it("has a panel for each of Accounted's six extensions and null for anything else", () => {
    for (const id of [
      "enable-banking",
      "cloud-backup",
      "stripe",
      "woocommerce",
      "shopify",
      "zettle",
    ]) {
      expect(getSettingsPanel(id)).not.toBeNull();
    }
    expect(getSettingsPanel("tic")).toBeNull();
  });
});
