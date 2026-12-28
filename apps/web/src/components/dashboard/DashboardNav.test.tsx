// @vitest-environment jsdom
/**
 * DashboardNav as the user meets it (Accounted pins it by source only, nav-favorites-wiring and nav-prefetch): the
 * gated menu, the row and area the URL lights, the favourites, the create actions, the byrå cockpit, the shell with
 * no company, and the phone's bar and menu sheet.
 */
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClientProvider } from "@tanstack/react-query";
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
  waitFor,
  within,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import DashboardNav, { type DashboardNavProps } from "./DashboardNav";
import { useClaimNavRow } from "./nav-row-claim";

const mocks = vi.hoisted(() => ({
  signOut: vi.fn(async () => undefined),
  saveUiState: vi.fn(async () => new Response("{}", { status: 200 })),
  badges: { pendingOperations: 0, inbox: 0 },
}));
vi.mock("@/lib/auth/session-client", () => ({
  signOutAndNavigate: mocks.signOut,
}));
vi.mock("@/lib/ui-state/client", async (original) => ({
  ...(await original<typeof import("@/lib/ui-state/client")>()),
  saveUiState: mocks.saveUiState,
}));
const logout = vi.fn();
const getAccessToken = async () => "token";
vi.mock("@/providers/auth", () => ({
  useAuth: () => ({ getAccessToken, logout }),
}));
vi.mock("@/components/agent/AgentSheetProvider", () => ({
  useAgentSheet: () => ({ identity: { displayName: null, avatarId: null } }),
}));
vi.mock("@/components/providers/FiscalScopeProvider", () => ({
  useFiscalScopeChoice: () => ({
    choice: "p26",
    periods: [{ id: "p26", name: "2026", locked_at: null, is_closed: false }],
    ready: true,
    setChoice: () => {},
  }),
}));
const nudge = vi.fn();
vi.mock("@/lib/hooks/use-worklist-badges", () => ({
  useWorklistBadges: () => ({ ...mocks.badges, nudge, refresh: vi.fn() }),
}));

const navGate = {
  entityType: "aktiebolag",
  surface: { hidden: [], notForLegalForm: [] },
  dimensionsEnabled: false,
  salesOrdersEnabled: false,
  quotesEnabled: true,
  hasWebshop: false,
  hasMileage: false,
  hasExpenseClaims: false,
  hasPosSales: false,
  arkivEnabled: false,
  agentsEnabled: false,
  inkorgV2Enabled: false,
  autogiroEnabled: false,
} as DashboardNavProps["navGate"];

const companyValue: CompanyContextValue = {
  company: { id: "c1", name: "Acme AB" },
  role: "owner",
  companies: [{ company: { id: "c1", name: "Acme AB" }, role: "owner" }],
  isTeamMember: false,
  team: null,
  byraTeam: null,
  isSandbox: false,
  capabilities: ["ai"],
  assistantAvailable: true,
  trialEndsAt: null,
  entitlementState: "paid",
  trialExpiredAt: null,
};

async function show(
  url: string,
  props: Partial<DashboardNavProps> = {},
  company: Partial<CompanyContextValue> = {},
  claim: string | null = null,
) {
  function Page() {
    useClaimNavRow(url.split("?")[0], claim);
    return <p>Sidan</p>;
  }
  const client = makeQueryClient();
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => (
        <CompanyProvider value={{ ...companyValue, ...company }}>
          <DashboardNav navGate={navGate} {...props}>
            <Page />
          </DashboardNav>
        </CompanyProvider>
      ),
      notFoundComponent: () => null,
    }),
    history: createMemoryHistory({ initialEntries: [url] }),
  });
  render(
    <QueryClientProvider client={client}>
      <IntlProvider locale="sv" messages={sv} onError={() => {}}>
        <TooltipProvider>
          <RouterProvider router={router} />
        </TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
  await act(() => router.load());
  await screen.findByText("Sidan");
  return { router, client };
}

const rail = () => screen.getByRole("navigation", { name: "Huvudnavigation" });
const sidebar = () =>
  document.querySelector<HTMLElement>("[data-shell-sidebar]")!;
const phoneBar = () =>
  document.querySelector<HTMLElement>("[data-mobile-nav]")!;
const hrefs = (el: HTMLElement) =>
  within(el)
    .queryAllByRole("link")
    .map((a) => a.getAttribute("href"));
const current = (el: HTMLElement) =>
  [...el.querySelectorAll("[aria-current=page]")].map((a) =>
    a.getAttribute("href"),
  );

beforeEach(() => {
  mocks.badges = { pendingOperations: 0, inbox: 0 };
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("DashboardNav", () => {
  it("lights the area and the row the URL belongs to, and nothing else", async () => {
    await show("/invoices/abc");
    expect(current(sidebar())).toEqual(["/invoices"]);
    expect(current(rail())).toHaveLength(1);
    expect(within(rail()).getByText(sv.nav.v3_sales)).toBeTruthy();
    expect(within(sidebar()).getByRole("heading").textContent).toBe(
      sv.nav.v3_sales,
    );
  });

  it("lights the row the page claims over the one the URL names", async () => {
    await show("/invoices/new", {}, {}, "/quotes");
    expect(current(sidebar())).toEqual(["/quotes"]);
  });

  it("hides a row the company's gates close", async () => {
    await show("/invoices", {
      navGate: { ...navGate, quotesEnabled: false } as typeof navGate,
    });
    expect(hrefs(sidebar())).toContain("/invoices");
    expect(hrefs(sidebar())).not.toContain("/quotes");
  });

  it("counts waiting work on Rutin only while some waits", async () => {
    mocks.badges = { pendingOperations: 4, inbox: 0 };
    await show("/pending");
    const row = sidebar().querySelector('a[href="/pending"]')!;
    expect(row.textContent).toMatch(/4$/);
    expect(nudge).toHaveBeenCalled();
  });

  it("draws the stored favourites the menu shows, and stores a press on a star", async () => {
    await show("/invoices", { navFavorites: ["/customers", "/not-a-page"] });
    const group = screen.getByRole("navigation", { name: "Favoriter" });
    expect(hrefs(group)).toEqual(["/customers"]);

    const row = sidebar().querySelector('a[href="/invoices"]')!.parentElement!;
    fireEvent.click(within(row).getByRole("button"));
    expect(hrefs(group)).toEqual(["/customers", "/invoices"]);
    await waitFor(() =>
      expect(mocks.saveUiState).toHaveBeenCalledWith({
        nav_favorites: ["/customers", "/not-a-page", "/invoices"],
      }),
    );
  });

  it("puts the favourites back when the save is refused", async () => {
    mocks.saveUiState.mockResolvedValueOnce(
      new Response("{}", { status: 500 }),
    );
    await show("/invoices", { navFavorites: ["/customers"] });
    const group = screen.getByRole("navigation", { name: "Favoriter" });
    const row = sidebar().querySelector('a[href="/invoices"]')!.parentElement!;
    fireEvent.click(within(row).getByRole("button"));
    expect(hrefs(group)).toHaveLength(2);
    await waitFor(() => expect(hrefs(group)).toEqual(["/customers"]));
  });

  it("navigates on a click, and re-reads the page on a click on its own link", async () => {
    window.history.replaceState(null, "", "/invoices");
    const { router, client } = await show("/invoices");
    const invalidate = vi.spyOn(client, "invalidateQueries");
    await act(async () => {
      fireEvent.click(sidebar().querySelector('a[href="/invoices"]')!);
    });
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(router.state.location.pathname).toBe("/invoices");

    await act(async () => {
      fireEvent.click(sidebar().querySelector('a[href="/customers"]')!);
    });
    await waitFor(() =>
      expect(router.state.location.pathname).toBe("/customers"),
    );
    expect(invalidate).toHaveBeenCalledTimes(1);
    window.history.replaceState(null, "", "/");
  });

  it("offers the invoicing-only role its own pages and account alone", async () => {
    await show("/invoices", {}, { role: "invoicer" });
    expect(hrefs(phoneBar())).toEqual(["/invoices", "/customers"]);
    expect(hrefs(sidebar())).not.toContain("/transactions");
    expect(hrefs(rail())).toContain("/settings/account");
    expect(hrefs(rail())).not.toContain("/settings");
  });

  it("is lean in the byrå cockpit: Byrå and settings, no company's menu", async () => {
    await show(
      "/clients",
      {},
      { byraTeam: { id: "t1", name: "Byrån", role: "owner" } },
    );
    expect(hrefs(rail())).toHaveLength(2);
    expect(hrefs(rail())).toContain("/settings/account?ctx=byra");
    expect(within(sidebar()).getByText("Byrån")).toBeTruthy();
    expect(hrefs(sidebar())).not.toContain("/invoices");
  });

  it("keeps the byrå scope of settings after a reload, by ?ctx=byra", async () => {
    const byraTeam = { id: "t1", name: "Byrån", role: "owner" as const };
    await show("/settings/account?ctx=byra", {}, { byraTeam });
    expect(hrefs(rail())).toHaveLength(2);
    cleanup();
    await show("/settings/account", {}, { byraTeam });
    expect(hrefs(rail()).length).toBeGreaterThan(5);
  });

  it("leads back to a cockpit on another host with a plain link", async () => {
    await show(
      "/",
      {},
      {
        byraTeam: {
          id: "t1",
          name: "Byrån",
          role: "member",
          cockpitHref: "https://byra.example.se/clients",
        },
      },
    );
    expect(hrefs(rail())).toContain("https://byra.example.se/clients");
  });

  it("shows the menu inert with no company, settings still open", async () => {
    await show(
      "/settings/account",
      {
        navGate: {
          entityType: "enskild_firma",
          surface: { hidden: [], notForLegalForm: [] },
        },
      },
      { company: null, companies: [], role: null },
    );
    expect(hrefs(rail()).filter(Boolean)).toEqual(["/settings"]);
    expect(
      rail().querySelectorAll("[aria-disabled=true]").length,
    ).toBeGreaterThan(4);
  });

  it("folds every area out in the phone's sheet, the current one open, and signs out", async () => {
    await show("/invoices", {
      extensionNavItems: [{ href: "/e/demo", label: "Demo", icon: "Puzzle" }],
    });
    expect(hrefs(phoneBar())).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: sv.nav.open_menu }));
    const sheet = screen.getByRole("dialog", { name: sv.nav.navigation_menu });
    expect(hrefs(sheet)).toEqual(
      expect.arrayContaining(["/invoices", "/e/demo", "/settings", "/help"]),
    );
    expect(hrefs(sheet)).not.toContain("/supplier-invoices");
    fireEvent.click(
      within(sheet).getByRole("button", { name: sv.nav.v2_purchases }),
    );
    expect(hrefs(sheet)).toContain("/supplier-invoices");
    expect(hrefs(sheet)).not.toContain("/invoices");

    fireEvent.click(
      within(sheet).getByRole("button", { name: sv.common.logout }),
    );
    expect(mocks.signOut).toHaveBeenCalledWith(
      getAccessToken,
      logout,
      "/login",
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: sv.nav.navigation_menu }),
      ).toBeNull(),
    );
  });

  it("signs a sandbox visitor out to the sandbox door, from the user menu", async () => {
    await show("/", { isSandbox: true, userName: "Anna Ek" });
    fireEvent.click(within(sidebar()).getByText("Anna Ek"));
    fireEvent.click(screen.getByText(sv.nav.logout_sandbox));
    expect(mocks.signOut).toHaveBeenCalledWith(
      getAccessToken,
      logout,
      "/sandbox",
    );
  });
});
