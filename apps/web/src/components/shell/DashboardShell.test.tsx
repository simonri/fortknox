// @vitest-environment jsdom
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
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import type { DashboardContext } from "@/lib/dashboard/context";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { DashboardShell } from "./DashboardShell";

// The props the shell hands two of its not-yet-ported children, recorded on the way to the real component (the
// stub until its owner lands), so the smoke test below still renders it.
const seen = vi.hoisted(() => ({
  navItems: [] as unknown[],
  seedSettings: [] as unknown[],
  identify: [] as { analyticsOn: boolean }[],
}));
// The mounts the layout's source tests pinned (support-deep-link, books-act-company-guard), drawn as markers so the
// order of the shell's children can be read off the DOM.
vi.mock("@/components/support/SupportDialogHost", () => ({
  SupportDialogHost: () => <i data-testid="support-dialog-host" />,
}));
vi.mock("@/components/dashboard/CompanyTabSync", () => ({
  default: () => <i data-testid="company-tab-sync" />,
}));
vi.mock("@/components/agent/AgentTrigger", () => ({
  default: () => <i data-testid="agent-trigger" />,
}));
vi.mock("@/components/support/SupportDock", () => ({
  SupportDock: () => <i data-testid="support-dock" />,
}));
vi.mock("@/lib/analytics/identify", () => ({
  identifySignedInPerson: (input: { analyticsOn: boolean }) => {
    seen.identify.push(input);
    return input.analyticsOn;
  },
}));
// The route shell swaps in its onboarding branch on the books path only; the
// test drives it with a flag.
const routeShell = vi.hoisted(() => ({ books: false }));
vi.mock("@/components/dashboard/DashboardRouteShell", () => ({
  DashboardRouteShell: ({
    onboarding,
    children,
  }: {
    onboarding: ReactNode;
    children: ReactNode;
  }) => <>{routeShell.books ? onboarding : children}</>,
}));
// The session-timeout controller (auth.web.02) polls the API's heartbeat as the signed-in user; this shell test
// renders without an auth provider or an API, so it stands in as nothing, as its stub rendered.
vi.mock("@/components/auth/SessionTimeoutController", () => ({
  SessionTimeoutController: () => null,
}));
// The sidebar and its user menu sign out through the auth provider; no test here signs out.
vi.mock("@/providers/auth", () => ({
  useAuth: () => ({ getAccessToken: async () => undefined, logout: () => {} }),
}));
vi.mock("@/components/dashboard/DashboardNav", async (importOriginal) => {
  const mod =
    await importOriginal<
      typeof import("@/components/dashboard/DashboardNav")
    >();
  return {
    ...mod,
    default: (props: Parameters<typeof mod.default>[0]) => {
      seen.navItems.push(props.extensionNavItems);
      return mod.default(props);
    },
  };
});
vi.mock("@/components/providers/ReferenceDataSeed", async (importOriginal) => {
  const mod =
    await importOriginal<
      typeof import("@/components/providers/ReferenceDataSeed")
    >();
  return {
    ...mod,
    ReferenceDataSeed: (props: Parameters<typeof mod.ReferenceDataSeed>[0]) => {
      seen.seedSettings.push(props.settings);
      return mod.ReferenceDataSeed(props);
    },
  };
});

// A render smoke test of the dashboard chrome with every not-yet-ported owner stubbed: the stubs the shell mounts on
// every page must render (children or nothing), never throw a PortStub.

afterEach(() => {
  cleanup();
  seen.navItems.length = 0;
  seen.seedSettings.length = 0;
  seen.identify.length = 0;
  routeShell.books = false;
});
// jsdom has no layout: the shell resets the panel's scroll on every route change.
beforeAll(() => {
  Element.prototype.scrollTo = () => {};
});

const companyContext = {
  company: { id: "c1", name: "Acme AB" },
  role: "owner",
  companies: [{ company: { id: "c1", name: "Acme AB" }, role: "owner" }],
  isTeamMember: false,
  team: null,
  byraTeam: null,
  foreignCompanies: [],
  isSandbox: false,
  capabilities: ["ai"],
  assistantAvailable: true,
  trialEndsAt: null,
  entitlementState: "paid",
  trialExpiredAt: null,
  lockedCompanyIds: [],
  assistantChatEnabled: true,
  addCompanyHref: "/select-company?choose=1",
  supportAssistant: false,
  bookingScreen: false,
  sendOrderSetup: false,
};

const surface = { hidden: [], notForLegalForm: [] };

const companyShell: DashboardContext = {
  shell: "company",
  companyId: "c1",
  user: { id: "u1", email: "a@b.se", fullName: "Anna", isAnonymous: false },
  bounceUrl: null,
  assistantAvailable: true,
  appName: "Fortknox",
  hideAssistantFab: false,
  uiState: {},
  acceptance: { pending: [], analyticsConsent: null },
  extensionNavItems: [],
  companyContext,
  settings: null,
  settingsError: false,
  seed: { fiscalPeriods: [], cashAccounts: [] },
  nav: { isSandbox: false, userName: "Anna", userEmail: "a@b.se" },
  navGate: {
    entityType: "aktiebolag",
    surface,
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
  },
  showDiscordInvite: false,
  agentIdentity: { displayName: "Anna", avatarId: null, isVerified: true },
  activeCompanyHomed: true,
  signpost: {
    activeCompanyName: "Acme AB",
    homedCompanies: [{ id: "c1", name: "Acme AB" }],
    foreignCompanies: [],
  },
  trialDialog: { state: "paid", initialAcknowledged: false },
  analytics: {
    user: { userId: "u1", email: "a@b.se", fullName: "Anna", role: "owner" },
    identityHash: null,
    company: {
      id: "c1",
      name: "Acme AB",
      entityType: "aktiebolag",
      accountingFramework: "k2",
      paysSalaries: false,
      trialEndsAt: null,
      capabilities: ["ai"],
    },
  },
};

async function renderInRouter(ui: () => ReactNode) {
  const router = createRouter({
    routeTree: createRootRoute({ component: ui }),
    history: createMemoryHistory({ initialEntries: ["/invoices"] }),
  });
  render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider locale="sv" messages={sv} onError={() => {}}>
        <TooltipProvider>
          <RouterProvider router={router} />
        </TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
  await act(() => router.load());
  return router;
}

describe("DashboardShell", () => {
  it("renders the page inside the company shell", async () => {
    await renderInRouter(() => (
      <DashboardShell context={companyShell} showSignpost={false}>
        <p>Sidan</p>
      </DashboardShell>
    ));
    expect(await screen.findByText("Sidan")).toBeTruthy();
    expect(document.getElementById("main-content")).not.toBeNull();
    expect(document.getElementById("dash-shell")).not.toBeNull();
    expect(screen.getByText("Hoppa till innehåll")).toBeTruthy();
  });

  it("replaces the page with the signpost", async () => {
    await renderInRouter(() => (
      <DashboardShell context={companyShell} showSignpost>
        <p>Sidan</p>
      </DashboardShell>
    ));
    await screen.findByText("Hoppa till innehåll");
    expect(screen.queryByText("Sidan")).toBeNull();
  });

  it("renders the no-company shell", async () => {
    await renderInRouter(() => (
      <DashboardShell
        context={{
          ...companyShell,
          shell: "no_company",
          companyId: null,
          navGate: { entityType: "enskild_firma", surface },
          companyContext: {
            ...companyContext,
            company: null,
            role: null,
            companies: [],
          },
        }}
        showSignpost={false}
      >
        <p>Kontot</p>
      </DashboardShell>
    ));
    expect(await screen.findByText("Kontot")).toBeTruthy();
    expect(document.getElementById("dash-shell")).toBeNull();
  });

  it("names the tab after the active company while the shell is mounted (generateMetadata)", async () => {
    document.title = "Appen";
    await renderInRouter(() => (
      <DashboardShell
        context={{ ...companyShell, settings: { company_name: " Acme AB " } }}
        showSignpost={false}
      >
        <p>Sidan</p>
      </DashboardShell>
    ));
    await screen.findByText("Sidan");
    expect(document.title).toMatch(/^Acme AB · \S/);
    cleanup();
    expect(document.title).toBe("Appen");

    // No settings row (and the shells without a company): the root's title stands.
    await renderInRouter(() => (
      <DashboardShell context={companyShell} showSignpost={false}>
        <p>Sidan</p>
      </DashboardShell>
    ));
    await screen.findByText("Sidan");
    expect(document.title).toBe("Appen");
  });

  it("opens the command palette on ⌘K and filters it", async () => {
    await renderInRouter(() => (
      <DashboardShell context={companyShell} showSignpost={false}>
        <p>Sidan</p>
      </DashboardShell>
    ));
    await screen.findByText("Sidan");
    await act(async () => {
      fireEvent.keyDown(document, { key: "k", metaKey: true });
    });
    // The palette is lazy: its first import (the dialog and the icon set) can take a while in a cold test run.
    const input = await screen.findByLabelText(
      "Sök eller skriv vad du vill göra",
      {},
      { timeout: 10_000 },
    );
    fireEvent.change(input, { target: { value: "faktura" } });
    // The area's create button carries the same words, outside the palette.
    const palette = input.closest<HTMLElement>("[role=dialog]")!;
    expect(within(palette).getAllByText("Ny faktura").length).toBeGreaterThan(
      0,
    );
    // The verified assistant takes the question too, under its own name.
    expect(screen.getByText('Fråga Anna istället: "faktura"')).toBeTruthy();
  });
  it("hands the extension nav items to the sidebar in every shell", async () => {
    const items = [{ href: "/e/demo", label: "Demo", icon: "Puzzle" }];
    const noCompany: DashboardContext = {
      ...companyShell,
      shell: "no_company",
      companyId: null,
      navGate: { entityType: "enskild_firma", surface },
      extensionNavItems: items,
    } as DashboardContext;
    const stale: DashboardContext = {
      ...companyShell,
      shell: "stale_company",
      navGate: { entityType: "enskild_firma", surface },
      extensionNavItems: items,
    } as DashboardContext;
    for (const context of [
      noCompany,
      stale,
      { ...companyShell, extensionNavItems: items },
    ]) {
      await renderInRouter(() => (
        <DashboardShell context={context} showSignpost={false}>
          <p>Sidan</p>
        </DashboardShell>
      ));
      await screen.findByText("Sidan");
      expect(seen.navItems.at(-1)).toEqual(items);
      cleanup();
    }
  });

  it("seeds null for a missing settings row, nothing for a failed read", async () => {
    for (const [context, expected] of [
      [{ ...companyShell, settings: null, settingsError: false }, null],
      [{ ...companyShell, settings: null, settingsError: true }, undefined],
      [
        {
          ...companyShell,
          settings: { company_id: "c1" },
          settingsError: false,
        },
        { company_id: "c1" },
      ],
    ] as const) {
      await renderInRouter(() => (
        <DashboardShell context={context} showSignpost={false}>
          <p>Sidan</p>
        </DashboardShell>
      ));
      await screen.findByText("Sidan");
      expect(seen.seedSettings.at(-1)).toStrictEqual(expected);
      expect(seen.seedSettings.length).toBeGreaterThan(0);
      cleanup();
      seen.seedSettings.length = 0;
    }
  });

  // Port of Accounted's src/app/(dashboard)/__tests__/support-deep-link.test.ts, "the ?support=1 deep link" (crm#1393):
  // the host was mounted only in the no-company shell, so the mail's link opened nothing for anyone with a company.
  it("mounts the support dialog host in every dashboard shell, the company one included", async () => {
    const noCompany = {
      ...companyShell,
      shell: "no_company",
      companyId: null,
      navGate: { entityType: "enskild_firma", surface },
    } as DashboardContext;
    const stale = {
      ...companyShell,
      shell: "stale_company",
      navGate: { entityType: "enskild_firma", surface },
    } as DashboardContext;
    for (const context of [noCompany, stale, companyShell]) {
      await renderInRouter(() => (
        <DashboardShell context={context} showSignpost={false}>
          <p>Sidan</p>
        </DashboardShell>
      ));
      await screen.findByText("Sidan");
      expect(screen.getAllByTestId("support-dialog-host")).toHaveLength(1);
      cleanup();
    }
  });

  it("the company shell (the one that identifies analytics) mounts it", async () => {
    await renderInRouter(() => (
      <DashboardShell context={companyShell} showSignpost={false}>
        <p>Sidan</p>
      </DashboardShell>
    ));
    await screen.findByText("Sidan");
    expect(seen.identify.length).toBeGreaterThan(0);
    expect(screen.getByTestId("support-dialog-host")).toBeTruthy();
  });

  // Port of Accounted's src/app/(dashboard)/__tests__/books-act-company-guard.test.ts: the cross-tab company guard
  // (CompanyTabSync) is mounted in every shell the layout renders, the books act's branch included.
  it("the books act branch mounts the guard, before the act itself", async () => {
    routeShell.books = true;
    await renderInRouter(() => (
      <DashboardShell context={companyShell} showSignpost={false}>
        <p>Akten</p>
      </DashboardShell>
    ));
    const act = await screen.findByText("Akten");
    const guards = screen.getAllByTestId("company-tab-sync");
    expect(guards).toHaveLength(1);
    expect(
      guards[0].compareDocumentPosition(act) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("every shell the layout returns mounts the guard", async () => {
    // No company yet (and a stale one), the home-domain signpost, the dashboard: each mounts it once.
    const noCompany = {
      ...companyShell,
      shell: "no_company",
      companyId: null,
      navGate: { entityType: "enskild_firma", surface },
    } as DashboardContext;
    for (const [context, signpost] of [
      [noCompany, false],
      [companyShell, true],
      [companyShell, false],
    ] as const) {
      await renderInRouter(() => (
        <DashboardShell context={context} showSignpost={signpost}>
          <p>Sidan</p>
        </DashboardShell>
      ));
      await screen
        .findByText("Hoppa till innehåll")
        .catch(() => screen.findByText("Sidan"));
      expect(screen.getAllByTestId("company-tab-sync")).toHaveLength(1);
      cleanup();
    }
  });

  it("the route shell swaps the two branches on the books path only", async () => {
    await renderInRouter(() => (
      <DashboardShell context={companyShell} showSignpost={false}>
        <p>Sidan</p>
      </DashboardShell>
    ));
    await screen.findByText("Sidan");
    // Off the books path the dashboard renders, with its skip link.
    expect(screen.getByText("Hoppa till innehåll")).toBeTruthy();
  });

  it("gives the corner to the support dock where the company has no chat", async () => {
    for (const [extra, expected] of [
      [{ assistantChatEnabled: true }, "agent-trigger"],
      [{ assistantChatEnabled: false, supportAssistant: true }, "support-dock"],
      [{ assistantChatEnabled: false, supportAssistant: false }, null],
    ] as const) {
      await renderInRouter(() => (
        <DashboardShell
          context={{
            ...companyShell,
            companyContext: { ...companyContext, ...extra },
          }}
          showSignpost={false}
        >
          <p>Sidan</p>
        </DashboardShell>
      ));
      await screen.findByText("Sidan");
      expect(screen.queryByTestId("agent-trigger") !== null).toBe(
        expected === "agent-trigger",
      );
      expect(screen.queryByTestId("support-dock") !== null).toBe(
        expected === "support-dock",
      );
      cleanup();
    }
  });

  it("never starts analytics for a person who switched it off", async () => {
    await renderInRouter(() => (
      <DashboardShell
        context={{
          ...companyShell,
          acceptance: { pending: [], analyticsConsent: false },
        }}
        showSignpost={false}
      >
        <p>Sidan</p>
      </DashboardShell>
    ));
    await screen.findByText("Sidan");
    expect(seen.identify.at(-1)?.analyticsOn).toBe(false);
  });
});
