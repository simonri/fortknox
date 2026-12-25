// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { createRouter } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FiscalScopeProvider } from "@/components/providers/FiscalScopeProvider";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route } from "@/routes/_app/transactions";
import { routeTree } from "@/routeTree.gen";

/**
 * banking.web.02 (no Accounted test renders the page): the /transactions route exists, loading.tsx's skeleton is its
 * pendingComponent, and the page mounts against the API reads that replaced its supabase-js queries, putting a
 * pending row in the inbox. The page's behaviour is pinned by the component and helper tests it imports.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch,
  apiFetcher: (input: RequestInfo | URL) => apiFetch(String(input)),
}));

const COMPANY = vi.hoisted(() => ({
  id: "11111111-1111-4111-8111-111111111111",
  name: "Testbolaget AB",
  entity_type: "aktiebolag",
}));
vi.mock("@/contexts/CompanyContext", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/contexts/CompanyContext")>();
  const value = {
    company: COMPANY,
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
  usePathname: () => "/transactions",
}));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({
    push: vi.fn(),
    replace: vi.fn(),
    refresh: vi.fn(),
    back: vi.fn(),
    prefetch: vi.fn(),
  }),
}));

const PENDING = {
  id: "22222222-2222-4222-8222-222222222222",
  company_id: COMPANY.id,
  date: "2026-03-05",
  description: "Kortköp Clas Ohlson",
  original_description: "Kortköp Clas Ohlson",
  merchant_name: null,
  amount: -249,
  currency: "SEK",
  amount_sek: null,
  exchange_rate: null,
  category: "uncategorized",
  is_business: null,
  is_ignored: false,
  journal_entry_id: null,
  potential_invoice_id: null,
  potential_supplier_invoice_id: null,
  potential_journal_entry_id: null,
  potential_rot_rut_payout_request_id: null,
  cash_account_id: null,
  import_source: "manual",
  document_id: null,
  transaction_voucher_links: [],
  created_at: "2026-03-05T10:00:00Z",
};

/** Ignored long ago: outside the newest-first window, so only the ignored read holds it. */
const IGNORED = {
  ...PENDING,
  id: "33333333-3333-4333-8333-333333333333",
  date: "2024-01-02",
  description: "Privat uttag",
  is_ignored: true,
  is_booked: false,
};

function respond(path: string): unknown {
  if (path.startsWith("/transactions/page-window")) return { data: [PENDING] };
  if (path === "/transactions/pending-rows") return { data: [PENDING] };
  if (path.startsWith("/transactions/ignored-rows")) return { data: [IGNORED] };
  if (path === "/transactions/giro-register")
    return { data: { own: [], suppliers: [] } };
  if (path === "/transactions/row-count") return { count: 2 };
  if (path === "/transactions/potential-matches")
    return {
      invoices: { data: [], error: null },
      supplier_invoices: { data: [], error: null },
      journal_entries: { data: [], error: null },
      rot_rut_payout_requests: { data: [], error: null },
    };
  return { data: [] };
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

describe("/transactions", () => {
  it("is routed", () => {
    const router = createRouter({ routeTree });
    expect(Object.keys(router.routesByPath)).toContain("/transactions");
  });

  it("paints the shared register silhouette while it loads", () => {
    const Pending = Route.options.pendingComponent;
    expect(Pending).toBeDefined();
    if (!Pending) return;
    const { container } = render(
      <IntlProvider locale="sv" messages={sv}>
        <Pending />
      </IntlProvider>,
    );
    const skeleton = container.firstElementChild;
    expect(skeleton?.className).toContain("animate-late");
    expect(skeleton?.getAttribute("aria-busy")).toBe("true");
    expect(skeleton?.querySelectorAll(".h-11.border-b-hairline")).toHaveLength(
      6,
    );
  });

  async function mount(
    answer: (path: string) => Response = (path) =>
      new Response(JSON.stringify(respond(path)), { status: 200 }),
  ) {
    apiFetch.mockImplementation(async (path: string) => answer(path));
    const Page = Route.options.component;
    if (!Page) throw new Error("no component");
    await Page.preload?.();
    const missing: string[] = [];
    render(
      <QueryClientProvider client={makeQueryClient()}>
        <IntlProvider
          locale="sv"
          messages={sv}
          onError={(error) => missing.push(error.message)}
          timeZone="Europe/Stockholm"
        >
          <FiscalScopeProvider>
            <Suspense>
              <Page />
            </Suspense>
          </FiscalScopeProvider>
        </IntlProvider>
      </QueryClientProvider>,
    );
    return missing;
  }

  it("mounts and puts a pending row read through the API in the inbox", async () => {
    const missing = await mount();

    expect((await screen.findAllByText(/Clas Ohlson/)).length).toBeGreaterThan(
      0,
    );
    expect(
      apiFetch.mock.calls.some(([p]) =>
        String(p).startsWith("/transactions/page-window"),
      ),
    ).toBe(true);
    // An ignored row is no work: it waits under Alla.
    expect(screen.queryByText(/Privat uttag/)).toBeNull();
    expect(missing).toEqual([]);
  });

  it("lists an ignored row older than the window under Alla, Ignorerade", async () => {
    await mount();
    await screen.findAllByText(/Clas Ohlson/);

    fireEvent.click(
      screen.getByRole("tab", { name: sv.transactions.mode_all }),
    );
    fireEvent.click(
      await screen.findByRole("tab", {
        name: new RegExp(sv.tx_history.filter_ignored),
      }),
    );

    expect((await screen.findAllByText(/Privat uttag/)).length).toBeGreaterThan(
      0,
    );
    expect(screen.queryByText(/Clas Ohlson/)).toBeNull();
  });

  it("says the list could not load, with a retry that reads it again", async () => {
    let failing = true;
    await mount((path) =>
      failing && path.startsWith("/transactions/page-window")
        ? new Response(JSON.stringify({ error: "boom" }), { status: 500 })
        : new Response(JSON.stringify(respond(path)), { status: 200 }),
    );
    const retry = await screen.findByRole("button", {
      name: sv.common.retry,
    });

    failing = false;
    fireEvent.click(retry);

    expect((await screen.findAllByText(/Clas Ohlson/)).length).toBeGreaterThan(
      0,
    );
  });
});
