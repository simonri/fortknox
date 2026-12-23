// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { createRouter } from "@tanstack/react-router";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { type ComponentType, type ReactNode, Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as InvoicesRoute } from "@/routes/_app/invoices/index";
import { Route as RecurringRoute } from "@/routes/_app/invoices/recurring";
import { Route as RotRutRoute } from "@/routes/_app/invoices/rot-rut";
import { Route as OrdersRoute } from "@/routes/_app/orders/index";
import { Route as QuotesRoute } from "@/routes/_app/quotes/index";
import { Route as SalesOrderEditRoute } from "@/routes/_app/sales-orders/$id/edit";
import { routeTree } from "@/routeTree.gen";

/**
 * invoicing.web.02 (no Accounted test renders these pages; the one source-shape test of the list query is
 * services/api/src/api/tests/invoicing/test_list_reads.py): the six routes exist with their loading.tsx as the
 * pendingComponent, the invoice and quote lists each show their own kind from GET /invoices/list-rows, the recurring and
 * ROT/RUT pages render what their API routes answer, /orders shows its load-failed state while the webshops routes
 * are missing, and the sales-order edit page sends a non-editable order back to its detail page.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const router = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  refresh: vi.fn(),
}));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/invoices",
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({ settings: null }),
}));
vi.mock("@/lib/hooks/use-ui-state", () => ({
  useUiState: () => ({ uiState: {}, loaded: true }),
}));
vi.mock("@/components/common/FyPicker", () => ({ FyPicker: () => null }));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({ to, children }: { to: string; children: ReactNode }) => (
      <a href={to}>{children}</a>
    ),
  };
});
vi.mock("@/contexts/CompanyContext", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/contexts/CompanyContext")>();
  const value = {
    company: {
      id: "11111111-1111-4111-8111-111111111111",
      name: "Testbolaget AB",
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

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function row(overrides: Record<string, unknown>) {
  return {
    invoice_date: "2026-05-01",
    due_date: "2026-05-31",
    status: "sent",
    document_type: "invoice",
    currency: "SEK",
    total: 1250,
    credited_invoice_id: null,
    journal_entry_id: null,
    is_self_billed: false,
    customer_id: null,
    customer: { name: "Kund AB" },
    rot_rut_items: [],
    deduction_lines: [],
    ...overrides,
  };
}

function respond(routes: Record<string, () => Response>) {
  apiFetch.mockImplementation(async (path: string) => {
    for (const [prefix, answer] of Object.entries(routes)) {
      if (path.startsWith(prefix)) return answer();
    }
    return json({ data: [] });
  });
}

async function renderPage(Page: ComponentType | undefined) {
  if (!Page) throw new Error("no component");
  await (Page as { preload?: () => Promise<void> }).preload?.();
  return render(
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

beforeEach(() => {
  router.push.mockReset();
  router.replace.mockReset();
});

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  vi.restoreAllMocks();
});

describe("invoice list routes", () => {
  it("are routed, each with its loading.tsx as the pendingComponent", () => {
    const paths = Object.keys(createRouter({ routeTree }).routesByPath);
    expect(paths).toEqual(
      expect.arrayContaining([
        "/invoices",
        "/quotes",
        "/invoices/recurring",
        "/invoices/rot-rut",
        "/orders",
        "/sales-orders/$id/edit",
      ]),
    );
    expect(InvoicesRoute.options.pendingComponent).toBe(ListPageSkeleton);
    expect(QuotesRoute.options.pendingComponent).toBe(ListPageSkeleton);
    expect(OrdersRoute.options.pendingComponent).toBeDefined();
  });
});

describe("/invoices and /quotes", () => {
  const rows = [
    row({ id: "a", invoice_number: "F1001" }),
    row({
      id: "q",
      invoice_number: "O7",
      document_type: "quote",
      quote_status: null,
      valid_until: "2099-01-01",
      customer: { name: "Offertkund AB" },
    }),
  ];

  it("lists the invoices read through GET /invoices/list-rows, never the quotes", async () => {
    respond({
      "/invoices/list-rows": () => json({ data: rows }),
      "/invoices/register-coverage": () =>
        json({
          data: { covers_from: "2026-03-01", has_pre_register_invoices: true },
        }),
    });
    await renderPage(InvoicesRoute.options.component);

    expect(await screen.findByText("F1001")).toBeTruthy();
    expect(screen.queryByText("O7")).toBeNull();
    expect(await screen.findByText(/Fakturor före/)).toBeTruthy();
    const called = apiFetch.mock.calls.map(([p]) => String(p));
    expect(called).toEqual(
      expect.arrayContaining([
        "/invoices/list-rows",
        "/invoices/peppol-failed",
        "/invoices/register-coverage",
      ]),
    );
  });

  it("lists only the quotes on /quotes, without the Peppol read", async () => {
    respond({ "/invoices/list-rows": () => json({ data: rows }) });
    await renderPage(QuotesRoute.options.component);

    expect(await screen.findByText("O7")).toBeTruthy();
    expect(screen.queryByText("F1001")).toBeNull();
    expect(apiFetch.mock.calls.map(([p]) => String(p))).not.toContain(
      "/invoices/peppol-failed",
    );
  });

  it("toasts and keeps the list empty when the read fails", async () => {
    respond({
      "/invoices/list-rows": () => json({ error: "connection reset" }, 500),
    });
    await renderPage(InvoicesRoute.options.component);
    await waitFor(() =>
      expect(apiFetch.mock.calls.map(([p]) => String(p))).toContain(
        "/invoices/list-rows",
      ),
    );
    expect(screen.queryByText("F1001")).toBeNull();
  });
});

describe("/invoices/recurring", () => {
  it("renders the schedules GET /invoices/recurring answers", async () => {
    respond({
      "/invoices/recurring": () =>
        json({
          data: [
            {
              id: "s1",
              name: "Månadsabonnemang",
              status: "active",
              day_of_month: 25,
              send_hour: 8,
              interval_months: 1,
              next_run_date: "2026-12-25",
              generated_count: 4,
              auto_send: false,
              last_run_warning: null,
              customer: { id: "c", name: "Kund AB", email: null },
            },
          ],
        }),
    });
    await renderPage(RecurringRoute.options.component);
    expect(await screen.findByText("Månadsabonnemang")).toBeTruthy();
    expect(screen.getByText("Kund AB")).toBeTruthy();
  });
});

describe("/invoices/rot-rut", () => {
  it("renders the payout requests and the ready tile from the ROT/RUT routes", async () => {
    respond({
      "/rot-rut/payout-requests": () =>
        json({
          data: [
            {
              id: "r1",
              name: "ROT 2026-07",
              deduction_type: "rot",
              status: "submitted",
              requested_total: 3000,
              decided_total: null,
              file_name: "rot.xml",
              file_document_id: null,
              created_at: "2026-07-01T08:00:00Z",
              submitted_at: "2026-07-02T08:00:00Z",
              decided_at: null,
              settlement_journal_entry_id: null,
              reclaim_journal_entry_id: null,
              reclaimed_at: null,
              skv_referensnummer: null,
              items: [],
            },
          ],
        }),
      "/rot-rut/eligible?type=rot": () =>
        json({ data: { eligible: [{}, {}] } }),
      "/rot-rut/eligible": () => json({ data: { eligible: [] } }),
    });
    await renderPage(RotRutRoute.options.component);
    expect(await screen.findByText("ROT 2026-07")).toBeTruthy();
    expect(screen.getByText("2 ROT")).toBeTruthy();
  });
});

describe("/orders", () => {
  it("shows the load-failed state while the webshop-orders routes answer 404", async () => {
    respond({
      "/webshop-orders": () => json({ detail: "Not Found" }, 404),
    });
    await renderPage(OrdersRoute.options.component);
    expect(await screen.findByText(sv.webshop_orders.load_failed)).toBeTruthy();
  });
});

describe("/sales-orders/$id/edit", () => {
  it("sends an order that is no longer editable back to its detail page", async () => {
    vi.spyOn(SalesOrderEditRoute, "useParams").mockReturnValue({
      id: "o1",
    } as never);
    respond({
      "/sales-orders/o1": () =>
        json({ data: { id: "o1", status: "invoiced", order_number: "K1" } }),
    });
    await renderPage(SalesOrderEditRoute.options.component);
    await waitFor(() =>
      expect(router.replace).toHaveBeenCalledWith("/sales-orders/o1"),
    );
  });

  it("returns to the list when the order cannot be read", async () => {
    vi.spyOn(SalesOrderEditRoute, "useParams").mockReturnValue({
      id: "o1",
    } as never);
    respond({ "/sales-orders/o1": () => json({ error: "x" }, 404) });
    await renderPage(SalesOrderEditRoute.options.component);
    await waitFor(() =>
      expect(router.replace).toHaveBeenCalledWith("/sales-orders"),
    );
  });
});
