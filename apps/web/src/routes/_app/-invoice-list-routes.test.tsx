// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import { QueryClientProvider } from "@tanstack/react-query";
import { createRouter } from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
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
  prefetch: vi.fn(),
}));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/invoices",
}));
const reference = vi.hoisted(() => ({ settings: null as unknown }));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({ settings: reference.settings }),
}));
const fiscalScope = vi.hoisted(() => ({
  period: null as Record<string, string> | null,
}));
vi.mock("@/components/providers/FiscalScopeProvider", () => ({
  useFiscalScope: () => ({
    periodId: fiscalScope.period?.id ?? null,
    period: fiscalScope.period,
    periods: [],
    ready: true,
    setPeriodId: () => {},
  }),
}));
vi.mock("@/lib/hooks/use-ui-state", () => ({
  useUiState: () => ({ uiState: {}, loaded: true }),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    Link: ({ to, children }: { to: string; children: ReactNode }) => (
      <a href={to}>{children}</a>
    ),
    useRouter: () => ({ history: { back: vi.fn() } }),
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
    deduction_total: 0,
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

const NO_FACTS = { data: { requests: [], invoices: [] } };

function calls(): string[] {
  return apiFetch.mock.calls.map(([p]) => String(p));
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
        <TooltipProvider>
          <Suspense>
            <Page />
          </Suspense>
        </TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  router.push.mockReset();
  router.replace.mockReset();
  fiscalScope.period = null;
  reference.settings = null;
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
  const list = {
    "/invoices/list-rows": () => json({ data: rows }),
    "/invoices/deduction-facts": () => json(NO_FACTS),
  };

  it("lists the invoices read through GET /invoices/list-rows, never the quotes", async () => {
    respond({
      ...list,
      "/invoices/register-coverage": () =>
        json({
          data: { covers_from: "2026-03-01", has_pre_register_invoices: true },
        }),
    });
    await renderPage(InvoicesRoute.options.component);

    expect(await screen.findByText("F1001")).toBeTruthy();
    expect(screen.queryByText("O7")).toBeNull();
    expect(await screen.findByText(/Fakturor före/)).toBeTruthy();
    expect(calls()).toEqual(
      expect.arrayContaining([
        "/invoices/list-rows?limit=1000&offset=0",
        "/invoices/deduction-facts",
        "/invoices/peppol-failed",
        "/invoices/collection-cases",
        "/invoices/register-coverage",
      ]),
    );
    // Every year is loaded: the rows answer for the company as a whole.
    expect(calls().join()).not.toContain("register-facts");
  });

  it("reads only the chosen fiscal year and asks for the rest of the register", async () => {
    fiscalScope.period = {
      id: "fy",
      period_start: "2026-01-01",
      period_end: "2026-12-31",
    };
    respond({
      ...list,
      "/invoices/list-rows": () => json({ data: [] }),
      "/invoices/register-facts": () =>
        json({ data: { any_row: true, any_past_due: false } }),
    });
    await renderPage(InvoicesRoute.options.component);

    // The company has invoices in another year: no start card.
    expect(await screen.findByText(sv.invoices.no_category_title)).toBeTruthy();
    expect(calls()).toEqual(
      expect.arrayContaining([
        "/invoices/list-rows?from=2026-01-01&to=2026-12-31&limit=1000&offset=0",
        "/invoices/register-facts",
      ]),
    );
  });

  it("lists only the quotes on /quotes, without the Peppol, collection and deduction reads", async () => {
    respond(list);
    await renderPage(QuotesRoute.options.component);

    expect(await screen.findByText("O7")).toBeTruthy();
    expect(screen.queryByText("F1001")).toBeNull();
    expect(calls()).toContain(
      "/invoices/list-rows?kind=quote&limit=1000&offset=0",
    );
    for (const path of [
      "/invoices/peppol-failed",
      "/invoices/collection-cases",
      "/invoices/deduction-facts",
    ])
      expect(calls()).not.toContain(path);
  });

  it("shows the newest page while the older rows load, then every row", async () => {
    const page = Array.from({ length: 1000 }, (_, i) =>
      row({ id: `n${i}`, invoice_number: `F${5000 - i}` }),
    );
    let release: (response: Response) => void = () => {};
    const older = new Promise<Response>((resolve) => {
      release = resolve;
    });
    apiFetch.mockImplementation(async (path: string) => {
      if (path.endsWith("offset=0")) return json({ data: page });
      if (path.endsWith("offset=1000")) return older;
      if (path.startsWith("/invoices/deduction-facts")) return json(NO_FACTS);
      return json({ data: [] });
    });
    await renderPage(InvoicesRoute.options.component);

    expect(await screen.findByText("F5000")).toBeTruthy();
    expect(screen.getByRole("status").textContent).toMatch(/1[\s\u00a0]?000/);
    release(json({ data: [row({ id: "old", invoice_number: "F1" })] }));
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  });

  it("joins the begäran onto its invoice in the ROT/RUT column", async () => {
    respond({
      "/invoices/list-rows": () =>
        json({
          data: [
            row({
              id: "a",
              invoice_number: "F1001",
              status: "paid",
              deduction_total: 3000,
            }),
          ],
        }),
      "/invoices/deduction-facts": () =>
        json({
          data: {
            requests: [
              {
                id: "r",
                status: "rejected",
                created_at: "2026-07-01T00:00:00Z",
                items: [{ invoice_id: "a" }],
              },
            ],
            invoices: [
              { id: "a", deduction_lines: [{ deduction_type: "rot" }] },
            ],
          },
        }),
    });
    await renderPage(InvoicesRoute.options.component);
    expect(
      await screen.findByText(sv.invoices.rot_rut_status_rejected),
    ).toBeTruthy();
  });

  it("chips the open collection case and lists it in Hos inkasso, not in Förfallna", async () => {
    respond({
      "/invoices/list-rows": () =>
        json({
          data: [row({ id: "a", invoice_number: "F1001", customer: null })],
        }),
      "/invoices/deduction-facts": () => json(NO_FACTS),
      "/invoices/collection-cases": () =>
        json({
          data: {
            open: [
              {
                invoice_id: "a",
                stage: "collection",
                in_collection: true,
                display_name: "Acme",
              },
            ],
            attention: null,
          },
        }),
    });
    await renderPage(InvoicesRoute.options.component);
    expect(await screen.findByText("F1001")).toBeTruthy();
    // Where the provider has the invoice outranks its overdue count.
    expect(
      within(screen.getByRole("table")).getByText(
        sv.collections.chip_in_collection,
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/^Förfallen/)).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: /Förfallna/ }));
    expect(screen.queryByText("F1001")).toBeNull();
  });

  it("says in place that the list failed and reads it again on Försök igen", async () => {
    let fail = true;
    respond({
      ...list,
      "/invoices/list-rows": () =>
        fail
          ? json({ error: "connection reset" }, 500)
          : json({ data: [rows[0]] }),
    });
    await renderPage(InvoicesRoute.options.component);
    expect(await screen.findByText(sv.invoices.load_failed_title)).toBeTruthy();
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText("F1001")).toBeTruthy();
  });

  it("fails the list when the deduction facts fail: a paid ROT invoice would read Att begära", async () => {
    respond({
      ...list,
      "/invoices/deduction-facts": () => json({ error: "x" }, 500),
    });
    await renderPage(InvoicesRoute.options.component);
    expect(await screen.findByText(sv.invoices.load_failed_title)).toBeTruthy();
    expect(screen.queryByText("F1001")).toBeNull();
  });
});

describe("/invoices/recurring", () => {
  const schedule = {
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
  };

  it("renders the schedules GET /invoices/recurring answers and searches their names and customers", async () => {
    respond({
      "/invoices/recurring": () =>
        json({
          data: [
            schedule,
            {
              ...schedule,
              id: "s2",
              name: "Hyra",
              customer: { id: "d", name: "Hyresgäst", email: null },
            },
          ],
        }),
    });
    await renderPage(RecurringRoute.options.component);
    expect(await screen.findByText("Månadsabonnemang")).toBeTruthy();
    expect(screen.getByText("Kund AB")).toBeTruthy();

    const search = screen.getByPlaceholderText(
      sv.invoice_recurring.search_placeholder,
    );
    fireEvent.change(search, { target: { value: "hyresg" } });
    expect(screen.queryByText("Månadsabonnemang")).toBeNull();
    expect(screen.getByText("Hyra")).toBeTruthy();
    fireEvent.change(search, { target: { value: "finns inte" } });
    fireEvent.click(
      screen.getByRole("button", { name: sv.common.clear_search }),
    );
    expect(screen.getByText("Månadsabonnemang")).toBeTruthy();
  });

  it("marks a schedule its last run warned about with a mark the keyboard reaches", async () => {
    const warning = "Kunden saknar e-postadress.";
    respond({
      "/invoices/recurring": () =>
        json({
          data: [
            { ...schedule, last_run_warning: warning },
            { ...schedule, id: "s2", name: "Hyra" },
          ],
        }),
    });
    await renderPage(RecurringRoute.options.component);
    await screen.findByText("Månadsabonnemang");
    const marks = screen.getAllByLabelText(warning);
    expect(marks).toHaveLength(1);
    expect(marks[0].getAttribute("tabindex")).toBe("0");
    marks[0].focus();
    expect(document.activeElement).toBe(marks[0]);
  });

  it("says in place that the schedules could not be read, never that there are none", async () => {
    let fail = true;
    respond({
      "/invoices/recurring": () =>
        fail ? json({ error: "x" }, 500) : json({ data: [schedule] }),
    });
    await renderPage(RecurringRoute.options.component);
    expect(
      await screen.findByText(sv.invoice_recurring.load_failed_title),
    ).toBeTruthy();
    expect(screen.queryByText(sv.invoice_recurring.empty_title)).toBeNull();
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText("Månadsabonnemang")).toBeTruthy();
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

  it("counts grön teknik as ready next to ROT", async () => {
    respond({
      "/rot-rut/payout-requests": () => json({ data: [] }),
      "/rot-rut/eligible?type=gron_teknik": () =>
        json({ data: { eligible: [{}, {}, {}] } }),
      "/rot-rut/eligible?type=rot": () => json({ data: { eligible: [{}] } }),
      "/rot-rut/eligible": () => json({ data: { eligible: [] } }),
    });
    await renderPage(RotRutRoute.options.component);
    expect(await screen.findByText(/^1 ROT · 3 /)).toBeTruthy();
    expect(screen.getByText("4")).toBeTruthy();
    expect(screen.getByText(sv.rot_rut_overview.empty_title)).toBeTruthy();
  });

  it("says that a ready count could not be read instead of counting it as 0", async () => {
    respond({
      "/rot-rut/payout-requests": () => json({ data: [] }),
      "/rot-rut/eligible?type=rut": () => json({ error: "x" }, 500),
      "/rot-rut/eligible": () => json({ data: { eligible: [] } }),
    });
    await renderPage(RotRutRoute.options.component);
    expect(
      await screen.findByText(sv.rot_rut_overview.eligible_load_failed),
    ).toBeTruthy();
    expect(screen.queryByText(sv.rot_rut_overview.tile_ready)).toBeNull();
  });

  it("shows the failed first read in place of the rows", async () => {
    respond({ "/rot-rut": () => json({ error: "x" }, 500) });
    await renderPage(RotRutRoute.options.component);
    expect(
      await screen.findByText(sv.rot_rut_overview.load_failed_title),
    ).toBeTruthy();
    expect(screen.queryByText(sv.rot_rut_overview.tile_at_skv)).toBeNull();
  });
});

describe("/orders", () => {
  it("shows the load-failed state while the webshop-orders routes answer 404", async () => {
    respond({
      "/webshop-orders": () => json({ detail: "Not Found" }, 404),
    });
    await renderPage(OrdersRoute.options.component);
    expect(
      await screen.findByText(sv.webshop_orders.load_failed_title),
    ).toBeTruthy();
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

  it("says the order is not there on a 404, and offers a retry when the read failed", async () => {
    vi.spyOn(SalesOrderEditRoute, "useParams").mockReturnValue({
      id: "o1",
    } as never);
    respond({ "/sales-orders/o1": () => json({ error: "x" }, 404) });
    await renderPage(SalesOrderEditRoute.options.component);
    expect(
      await screen.findByText(sv.sales_order_detail.not_found),
    ).toBeTruthy();
    cleanup();
    respond({ "/sales-orders/o1": () => json({ error: "x" }, 500) });
    await renderPage(SalesOrderEditRoute.options.component);
    expect(
      await screen.findByText(sv.sales_order_form.load_failed_title),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: sv.common.retry })).toBeTruthy();
    expect(router.replace).not.toHaveBeenCalled();
  });
});
