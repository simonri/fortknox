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

// integrations_core.web.05: MailConnectionsPanel, WhatsAppLinkPanel (PushNotificationsWorkspace deleted at the pin,
// TicWorkspace with integrations_core.delta.04) and the settings-panel registry. Accounted had no tests of them (0/0).
// These pin the TS behavior the port keeps (the WhatsApp link flows, the viewer lock) and what the port changed
// (requests through apiFetch without /api, the mail group gated by the catalog, which loads where Accounted's set was
// a build-time constant). SettingsRows (tenancy) is a throwing stub, mocked here as plain markup.

const apiFetchMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: apiFetchMock }));

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));

const companyRole = vi.hoisted(() => ({ role: "owner" as string | null }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({
    company: { id: "co-1", name: "Alfa AB" },
    role: companyRole.role,
    companies: [
      { company: { id: "co-1", name: "Alfa AB" }, role: "owner" },
      { company: { id: "co-2", name: "Beta AB" }, role: "owner" },
    ],
  }),
  useCapability: () => true,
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

const { MailConnectionsPanel } = await import("./MailConnectionsPanel");
const { WhatsAppLinkPanel } = await import("./WhatsAppLinkPanel");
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
  companyRole.role = "owner";
  catalogState.slugs = [];
  catalogState.pending = false;
});
afterEach(() => cleanup());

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
    // LoadError, the shared failed-load block, with the common retry.
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(
      await screen.findByRole("button", {
        name: sv.settings_whatsapp.connect_button,
      }),
    ).toBeTruthy();
  });

  it("refuses linking, unmuting and the default company to a read-only member, but not the revoke", async () => {
    companyRole.role = "viewer";
    let linked = false;
    apiFetchMock.mockImplementation(async () =>
      json({
        data: linked
          ? { linked: true, phoneMasked: "+46 70 *** ** 12", muted: true }
          : { linked: false },
      }),
    );
    const first = render(wrap(<WhatsAppLinkPanel />));
    const connect = (await screen.findByRole("button", {
      name: sv.settings_whatsapp.connect_button,
    })) as HTMLButtonElement;
    expect(connect.disabled).toBe(true);
    expect(connect.title).toBe(sv.common.viewer_disabled_tooltip);
    first.unmount();

    linked = true;
    render(wrap(<WhatsAppLinkPanel />));
    const unmute = (await screen.findByRole("button", {
      name: sv.settings_whatsapp.unmute_button,
    })) as HTMLButtonElement;
    expect(unmute.disabled).toBe(true);
    expect(
      (
        screen.getByLabelText(
          sv.settings_whatsapp.default_company_label,
        ) as HTMLSelectElement
      ).disabled,
    ).toBe(true);
    expect(
      (
        screen.getByRole("button", {
          name: sv.settings_whatsapp.revoke_button,
        }) as HTMLButtonElement
      ).disabled,
    ).toBe(false);
  });

  it("shows the settings rows' skeleton while the status loads", async () => {
    apiFetchMock.mockImplementation(() => new Promise(() => {}));
    const { container } = render(wrap(<WhatsAppLinkPanel />));
    const busy = container.querySelector('[aria-busy="true"]');
    expect(busy?.getAttribute("aria-label")).toBe(sv.settings_whatsapp.loading);
  });
});

// ── The settings-panel registry (PushNotificationsWorkspace was deleted upstream, integrations_core.delta.03) ─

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
