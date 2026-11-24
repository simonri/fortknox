// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { createRouter } from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { type ComponentType, type ReactNode, Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as SalesOrderDetailRoute } from "@/routes/_app/sales-orders/$id/index";
import { Route as SalesOrdersRoute } from "@/routes/_app/sales-orders/index";
import { Route as NewSalesOrderRoute } from "@/routes/_app/sales-orders/new";
import { Route as InvoiceActionRoute } from "@/routes/invoice-action/$token";
import { routeTree } from "@/routeTree.gen";

/**
 * invoicing.web.03 (no Accounted test renders these pages): the sales-order list, new and detail routes and the
 * public invoice-action page exist, the list and detail pages render what GET /sales-orders and
 * GET /sales-orders/{id} answer, the detail page reads its invoices through GET /invoices?sales_order_id= and never
 * the source document (Accounted's read of it always failed, DECISIONS invoicing.web.03), and the invoice-action page
 * shows the reminder GET /invoices/reminders/action answers and posts the customer's answer.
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
  usePathname: () => "/sales-orders",
}));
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

function respond(routes: Record<string, () => Response>) {
  apiFetch.mockImplementation(async (path: string) => {
    for (const [prefix, answer] of Object.entries(routes)) {
      if (path.startsWith(prefix)) return answer();
    }
    return json({ data: [] });
  });
}

function order(overrides: Record<string, unknown> = {}) {
  return {
    id: "o1",
    order_number: "OR-7",
    status: "confirmed",
    order_date: "2026-05-01",
    requested_delivery_date: null,
    last_delivery_date: null,
    delivery_progress: "none",
    invoicing_progress: "none",
    currency: "SEK",
    subtotal: 1000,
    vat_amount: 250,
    total: 1250,
    customer: { id: "c1", name: "Kund AB" },
    source_invoice_id: null,
    items: [
      {
        id: "i1",
        line_type: "product",
        sort_order: 1,
        description: "Skruv",
        quantity: 10,
        unit: "st",
        delivered_qty: 0,
        invoiced_qty: 0,
        unit_price: 100,
        discount_percent: 0,
        vat_rate: 25,
        line_total: 1000,
      },
    ],
    ...overrides,
  };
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

describe("sales-order and invoice-action routes", () => {
  it("are routed, the sales-order pages with sales-orders/loading.tsx as the pendingComponent", () => {
    const paths = Object.keys(createRouter({ routeTree }).routesByPath);
    expect(paths).toEqual(
      expect.arrayContaining([
        "/sales-orders",
        "/sales-orders/new",
        "/sales-orders/$id",
        "/invoice-action/$token",
      ]),
    );
    expect(SalesOrdersRoute.options.pendingComponent).toBe(ListPageSkeleton);
    expect(NewSalesOrderRoute.options.pendingComponent).toBe(ListPageSkeleton);
    expect(SalesOrderDetailRoute.options.pendingComponent).toBe(
      ListPageSkeleton,
    );
  });
});

describe("/sales-orders", () => {
  it("lists the orders GET /sales-orders answers", async () => {
    respond({ "/sales-orders": () => json({ data: [order()] }) });
    await renderPage(SalesOrdersRoute.options.component);
    expect(await screen.findByText("Kund AB")).toBeTruthy();
    expect(screen.getByText("OR-7")).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledWith("/sales-orders");
  });
});

describe("/sales-orders/$id", () => {
  it("shows the order and its invoices, and labels the source as the proforma without reading it", async () => {
    vi.spyOn(SalesOrderDetailRoute, "useParams").mockReturnValue({ id: "o1" });
    respond({
      "/sales-orders/o1": () =>
        json({ data: order({ source_invoice_id: "q1" }) }),
      "/invoices?sales_order_id=o1": () =>
        json({
          data: [
            {
              id: "f1",
              invoice_number: "F1001",
              status: "sent",
              total: 1250,
              currency: "SEK",
            },
          ],
        }),
    });
    await renderPage(SalesOrderDetailRoute.options.component);
    expect(await screen.findByText("Skruv")).toBeTruthy();
    expect(await screen.findByText("F1001")).toBeTruthy();
    expect(
      screen.getByText(sv.sales_order_detail.source_proforma),
    ).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledWith(
      "/invoices?sales_order_id=o1&limit=200",
    );
    expect(apiFetch).not.toHaveBeenCalledWith("/invoices/q1");
  });

  it("sends a failed load back to the list", async () => {
    vi.spyOn(SalesOrderDetailRoute, "useParams").mockReturnValue({ id: "o1" });
    respond({ "/sales-orders/o1": () => json({ error: "x" }, 404) });
    await renderPage(SalesOrderDetailRoute.options.component);
    await waitFor(() =>
      expect(router.push).toHaveBeenCalledWith("/sales-orders"),
    );
  });
});

describe("/invoice-action/$token", () => {
  const reminder = {
    invoiceNumber: "F1001",
    invoiceDate: "2026-04-01",
    dueDate: "2026-05-01",
    total: 1250,
    currency: "SEK",
    customerName: "Kund AB",
    reminderLevel: 1,
    alreadyResponded: false,
    previousResponse: null,
    interestAmount: 0,
    interestRate: 0,
    interestFromDate: null,
    interestDays: null,
    reminderFee: 0,
    totalDue: 1250,
  };

  it("shows the reminder and records the customer's answer", async () => {
    vi.spyOn(InvoiceActionRoute, "useParams").mockReturnValue({ token: "t1" });
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) =>
      init?.method === "POST"
        ? json({ message: "Tack! Vi har noterat din betalning." })
        : json(reminder),
    );
    await renderPage(InvoiceActionRoute.options.component);
    expect(await screen.findByText("Betalningspåminnelse")).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledWith(
      "/invoices/reminders/action?token=t1",
    );
    fireEvent.click(screen.getByText("Jag har betalat"));
    expect(
      await screen.findByText("Tack! Vi har noterat din betalning."),
    ).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledWith("/invoices/reminders/action", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: "t1", action: "marked_paid" }),
    });
  });

  it("shows an invalid link when the token is refused", async () => {
    vi.spyOn(InvoiceActionRoute, "useParams").mockReturnValue({ token: "bad" });
    respond({
      "/invoices/reminders/action": () =>
        json({ error: "Ogiltig eller utgången länk" }, 404),
    });
    await renderPage(InvoiceActionRoute.options.component);
    expect(await screen.findByText("Ogiltig länk")).toBeTruthy();
    expect(screen.getByText("Ogiltig eller utgången länk")).toBeTruthy();
  });
});
