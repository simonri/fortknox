// @vitest-environment jsdom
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
import { afterEach, beforeAll, describe, expect, it } from "vitest";
import type { DashboardContext } from "@/lib/dashboard/context";
import { RENDERED_PORT_STUBS } from "@/lib/port-stub";
import { DashboardShell } from "./DashboardShell";

// A render smoke test of the dashboard chrome with every not-yet-ported owner stubbed: the stubs the shell mounts on
// every page must render (children or nothing), never throw a PortStub.

afterEach(cleanup);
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
};

const companyShell: DashboardContext = {
  shell: "company",
  companyId: "c1",
  user: { id: "u1", email: "a@b.se", fullName: "Anna", isAnonymous: false },
  bounceUrl: null,
  assistantAvailable: true,
  appName: "Fortknox",
  hideAssistantFab: false,
  uiState: {},
  companyContext,
  settings: null,
  seed: { fiscalPeriods: [], cashAccounts: [] },
  nav: {
    companyName: "Acme AB",
    entityType: "aktiebolag",
    paysSalaries: false,
    dimensionsEnabled: false,
    salesOrdersEnabled: false,
    quotesEnabled: true,
    hasWebshop: false,
    hasMileage: false,
    hasExpenseClaims: false,
    arkivEnabled: false,
    agentsEnabled: false,
    isSandbox: false,
    userName: "Anna",
    userEmail: "a@b.se",
  },
  extensionNavItems: [],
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
    <IntlProvider locale="sv" messages={{}} onError={() => {}}>
      <RouterProvider router={router} />
    </IntlProvider>,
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
    expect(
      RENDERED_PORT_STUBS.has(
        "src/contexts/CompanyContext.tsx:CompanyProvider",
      ),
    ).toBe(true);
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
    const input = await screen.findByLabelText(
      "Sök eller skriv vad du vill göra",
    );
    fireEvent.change(input, { target: { value: "moms" } });
    expect(screen.getByText("Visa rapport: Momsdeklaration")).toBeTruthy();
    // The verified assistant takes the question too, under its own name.
    expect(screen.getByText('Fråga Anna istället: "moms"')).toBeTruthy();
  });
});
