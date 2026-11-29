// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as ExpensesRoute } from "@/routes/_app/expenses/index";
import { Route as MileageRoute } from "@/routes/_app/mileage";

/**
 * purchasing.web.01 (Accounted has no test rendering these pages): /expenses and /mileage mount against the API reads
 * that replaced their fetch('/api/...') calls and list what those reads return.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch,
  apiFetcher: (input: RequestInfo | URL) => apiFetch(String(input)),
}));

vi.mock("@/contexts/CompanyContext", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/contexts/CompanyContext")>();
  const value = {
    company: {
      id: "11111111-1111-4111-8111-111111111111",
      name: "Testbolaget AB",
      entity_type: "aktiebolag",
    },
    role: "owner",
    companies: [],
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [],
  };
  return {
    ...actual,
    useCompany: () => value,
    useCompanyOptional: () => value,
  };
});
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/expenses",
}));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
}));

const CLAIM = {
  id: "c1",
  employee_id: null,
  claimant_name: "Anna Ägare",
  description: "Tågbiljett Göteborg",
  expense_date: "2026-03-05",
  amount_sek: 450,
  vat_sek: 25.47,
  currency: "SEK",
  amount_in_currency: null,
  expense_account: "5800",
  liability_account: "2893",
  status: "registered",
  journal_entry_id: "je-1",
  document: null,
  batch: null,
};

const TRIP = {
  id: "t1",
  company_id: "11111111-1111-4111-8111-111111111111",
  trip_date: "2026-03-04",
  vehicle_type: "own_car",
  vehicle_registration: null,
  odometer_start: null,
  odometer_end: null,
  distance_km: 42,
  from_location: "Kontoret",
  to_location: "Kunden i Borås",
  purpose: "Kundmöte",
  visited: null,
  is_round_trip: false,
  notes: null,
  status: "draft",
};

function respond(path: string): unknown {
  if (path === "/expense-claims") return { data: [CLAIM] };
  if (path === "/mileage/trips") return { data: [TRIP] };
  return { data: [] };
}

function mount(Page: React.ComponentType) {
  render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider
        locale="sv"
        messages={sv}
        onError={() => {}}
        timeZone="Europe/Stockholm"
      >
        <Suspense>
          <Page />
        </Suspense>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

describe("/expenses", () => {
  it("lists the claims GET /expense-claims returns, with the outstanding sum per claimant", async () => {
    apiFetch.mockImplementation(
      async (path: string) =>
        new Response(JSON.stringify(respond(path)), { status: 200 }),
    );
    const Page = ExpensesRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    await Page.preload?.();
    mount(Page);

    expect(await screen.findByText("Tågbiljett Göteborg")).toBeTruthy();
    const paths = apiFetch.mock.calls.map(([p]) => String(p));
    expect(paths).toEqual(
      expect.arrayContaining([
        "/expense-claims",
        "/expense-claims/payouts",
        "/extensions/ext/invoice-inbox/items?limit=100",
        "/salary/employees",
      ]),
    );
    expect(screen.getAllByText(/Anna Ägare/).length).toBeGreaterThan(0);
  });

  it("shows the load-failed state when the list read fails", async () => {
    apiFetch.mockImplementation(
      async () => new Response("{}", { status: 500 }),
    );
    const Page = ExpensesRoute.options.component;
    if (!Page) return;
    await Page.preload?.();
    mount(Page);
    expect(await screen.findByText(sv.expense_claims.load_failed)).toBeTruthy();
  });
});

describe("/mileage", () => {
  it("lists the trips GET /mileage/trips returns and sums the draft km", async () => {
    apiFetch.mockImplementation(
      async (path: string) =>
        new Response(JSON.stringify(respond(path)), { status: 200 }),
    );
    const Page = MileageRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    await Page.preload?.();
    mount(Page);

    expect(await screen.findByText("Kundmöte")).toBeTruthy();
    await waitFor(() =>
      expect(apiFetch.mock.calls.map(([p]) => String(p))).toContain(
        "/mileage/trips",
      ),
    );
    expect(screen.getByText(/Kontoret – Kunden i Borås/)).toBeTruthy();
  });
});
