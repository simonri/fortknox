// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import { act, cleanup, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SettingsProvider } from "@/components/settings/useSettings";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import sv from "@/messages/sv.json";
import { CompanySettingsContent } from "./CompanySettingsContent";
import { MembersSettingsContent } from "./MembersSettingsContent";

/**
 * The /settings/company and /settings/members sections render their pages over the API (GET /settings,
 * GET /company/profile, GET /company/members): what the /settings redirect, the legacy ?tab=company and ?tab=members
 * links and AccountDangerZone's "Hantera" land on. None of the stubs their trees import is called while they render.
 */

const SETTINGS = {
  id: "s1",
  company_id: "c1",
  user_id: "u1",
  entity_type: "aktiebolag",
  company_name: "Acme AB",
  org_number: "5560125790",
  address_line1: "Storgatan 1",
  postal_code: "11122",
  city: "Stockholm",
  aktiekapital: 25000,
  antal_aktier: 500,
};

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

const requested: string[] = [];

beforeEach(() => {
  requested.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(input instanceof Request ? input.url : String(input));
      requested.push(url.pathname);
      if (url.pathname.endsWith("/settings")) return json({ data: SETTINGS });
      if (url.pathname.endsWith("/company/profile"))
        return json({
          data: {
            tic_snapshot: null,
            tic_snapshot_fetched_at: null,
            org_number: "5560125790",
          },
        });
      if (url.pathname.endsWith("/company/members"))
        return json({
          data: {
            members: [
              {
                id: "m1",
                user_id: "u1",
                role: "owner",
                email: "anna@acme.se",
                full_name: "Anna",
                created_at: "2026-01-01T00:00:00Z",
              },
            ],
            invitations: [],
          },
        });
      return json({ data: null });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function renderSection(section: () => ReactNode) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => (
        <QueryClientProvider client={queryClient}>
          <IntlProvider locale="sv" messages={sv} onError={() => {}}>
            <CompanyProvider value={COMPANY}>
              <SettingsProvider>{section()}</SettingsProvider>
            </CompanyProvider>
          </IntlProvider>
        </QueryClientProvider>
      ),
    }),
    history: createMemoryHistory({ initialEntries: ["/settings/company"] }),
  });
  render(<RouterProvider router={router} />);
  await act(() => router.load());
}

describe("settings sections render", () => {
  it("renders the company section over GET /settings and GET /company/profile", async () => {
    await renderSection(() => <CompanySettingsContent />);
    expect(
      await screen.findByRole("heading", { name: sv.settings_nav.company }),
    ).toBeTruthy();
    expect(await screen.findByDisplayValue("Storgatan 1")).toBeTruthy();
    expect(await screen.findByText("Bolagsuppgifter")).toBeTruthy();
    expect(requested).toContain("/settings");
    expect(requested).toContain("/company/profile");
  });

  it("renders the members section over GET /company/members", async () => {
    await renderSection(() => <MembersSettingsContent />);
    expect(
      await screen.findByRole("heading", { name: sv.settings_nav.members }),
    ).toBeTruthy();
    expect(await screen.findByText("anna@acme.se")).toBeTruthy();
    expect(requested).toContain("/company/members");
  });
});
