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
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as EditSalesOrderRoute } from "@/routes/_app/sales-orders/$id/edit";
import { Route as SalesOrderDetailRoute } from "@/routes/_app/sales-orders/$id/index";
import { Route as SalesOrdersRoute } from "@/routes/_app/sales-orders/index";
import { Route as NewSalesOrderRoute } from "@/routes/_app/sales-orders/new";
import { Route as InvoiceActionRoute } from "@/routes/invoice-action/$token";
import { routeTree } from "@/routeTree.gen";

/**
 * invoicing.web.03 (no Accounted test renders these pages): the sales-order list, new and detail routes and the
 * public invoice-action page exist, the list and detail pages render what GET /sales-orders and
 * GET /sales-orders/{id} answer (the detail's "Skapad från" row from its source_document), the detail page reads its
 * invoices through GET /invoices?sales_order_id=, and the invoice-action page shows the reminder
 * GET /invoices/reminders/action answers, in the customer's language, and posts the customer's answer.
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

  it("keeps a failed load on the page with a retry, not as an empty list", async () => {
    apiFetch.mockResolvedValueOnce(json({ error: "x" }, 500));
    await renderPage(SalesOrdersRoute.options.component);
    expect(
      await screen.findByText(sv.sales_orders.load_failed_title),
    ).toBeTruthy();
    expect(screen.queryByText(sv.sales_orders.empty_title)).toBeNull();
    respond({ "/sales-orders": () => json({ data: [order()] }) });
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText("Kund AB")).toBeTruthy();
  });
});

describe("/sales-orders/$id", () => {
  it("shows the order and its invoices, and names the offert it was created from", async () => {
    vi.spyOn(SalesOrderDetailRoute, "useParams").mockReturnValue({ id: "o1" });
    respond({
      "/sales-orders/o1": () =>
        json({
          data: order({
            source_invoice_id: "q1",
            source_document: { document_type: "quote", invoice_number: "O-9" },
            invoice_marking: "PO-4711",
          }),
        }),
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
    expect(screen.getByText("Offert O-9").getAttribute("href")).toBe(
      "/invoices/q1",
    );
    expect(screen.getByText("PO-4711")).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledWith(
      "/invoices?sales_order_id=o1&limit=200",
    );
    expect(apiFetch).not.toHaveBeenCalledWith("/invoices/q1");
  });

  it("says the order is not there on a 404 and offers a retry on any other failure", async () => {
    vi.spyOn(SalesOrderDetailRoute, "useParams").mockReturnValue({ id: "o1" });
    respond({ "/sales-orders/o1": () => json({ error: "x" }, 404) });
    await renderPage(SalesOrderDetailRoute.options.component);
    expect(
      await screen.findByText(sv.sales_order_detail.not_found),
    ).toBeTruthy();
    cleanup();

    respond({ "/sales-orders/o1": () => json({ error: "x" }, 500) });
    await renderPage(SalesOrderDetailRoute.options.component);
    expect(
      await screen.findByText(sv.sales_order_detail.load_failed_title),
    ).toBeTruthy();
    respond({ "/sales-orders/o1": () => json({ data: order() }) });
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText("Skruv")).toBeTruthy();
    expect(router.push).not.toHaveBeenCalled();
  });
});

describe("/sales-orders/$id/edit", () => {
  it("saves the order's Märkning from the top bar's button", async () => {
    vi.spyOn(EditSalesOrderRoute, "useParams").mockReturnValue({ id: "o1" });
    respond({
      "/sales-orders/o1": () =>
        json({ data: order({ customer_id: "c1", invoice_marking: "PO-1" }) }),
      "/customers": () =>
        json({
          data: [
            { id: "c1", name: "Kund AB", customer_type: "swedish_business" },
          ],
        }),
    });
    await renderPage(EditSalesOrderRoute.options.component);
    const marking = await screen.findByDisplayValue("PO-1");
    fireEvent.change(marking, { target: { value: "PO-4711 " } });
    const save = screen.getByRole("button", {
      name: sv.sales_order_form.submit_edit,
    });
    expect(save.getAttribute("form")).toBe(marking.closest("form")?.id);
    fireEvent.submit(marking.closest("form") as HTMLFormElement);
    await waitFor(() =>
      expect(apiFetch).toHaveBeenCalledWith(
        "/sales-orders/o1",
        expect.objectContaining({ method: "PATCH" }),
      ),
    );
    const [, init] = apiFetch.mock.calls.find(
      ([, init]) => init?.method === "PATCH",
    ) as [string, RequestInit];
    expect(JSON.parse(String(init.body)).invoice_marking).toBe("PO-4711");
  });
});

describe("/invoice-action/$token", () => {
  function view(overrides: Record<string, unknown> = {}) {
    return {
      language: "sv",
      companyName: "Säljaren AB",
      customerName: "Kund AB",
      invoiceNumber: "F1001",
      invoiceDate: "2026-04-01",
      dueDate: "2026-05-01",
      currency: "SEK",
      amount: 1250,
      paid: 0,
      remaining: 1250,
      closedAs: null,
      reminderLevel: 1,
      alreadyResponded: false,
      previousResponse: null,
      interestAmount: 0,
      interestRate: 0,
      interestDays: null,
      reminderFee: 0,
      reminderFeeCurrency: "SEK",
      totalDue: 1250,
      feeDueSeparately: 0,
      ...overrides,
    };
  }

  async function open(
    overrides: Record<string, unknown> = {},
    answer: () => Response = () => json({ success: true }),
  ) {
    vi.spyOn(InvoiceActionRoute, "useParams").mockReturnValue({ token: "t1" });
    apiFetch.mockImplementation(async (_path: string, init?: RequestInit) =>
      init?.method === "POST"
        ? answer()
        : json({ view: view(overrides), brand: null }),
    );
    await renderPage(InvoiceActionRoute.options.component);
  }

  it("shows what is left to pay and records the customer's answer with a note", async () => {
    await open();
    expect(await screen.findByText("Faktura F1001")).toBeTruthy();
    expect(screen.getByText(/^1\s250,00 SEK$/)).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledWith(
      "/invoices/reminders/action?token=t1",
    );
    const send = screen.getByRole("button", { name: sv.invoice_action.send });
    expect((send as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByText(sv.invoice_action.disputed_option));
    fireEvent.change(
      screen.getByPlaceholderText(sv.invoice_action.note_disputed),
      { target: { value: " Fel antal timmar " } },
    );
    fireEvent.click(send);
    expect(await screen.findByText(sv.invoice_action.thanks)).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledWith("/invoices/reminders/action", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        token: "t1",
        action: "disputed",
        note: "Fel antal timmar",
      }),
    });
  });

  it("is worded in the customer's language, not the visitor's", async () => {
    await open({ language: "en" });
    expect(await screen.findByText(en.invoice_action.paid_option)).toBeTruthy();
    expect(screen.getByText("1,250.00 SEK")).toBeTruthy();
    expect(screen.queryByText(sv.invoice_action.paid_option)).toBeNull();
  });

  it("asks nothing on a credited invoice and does not call it paid", async () => {
    await open({ closedAs: "credited", remaining: 0, totalDue: 0 });
    expect(await screen.findByText(/har krediterat fakturan/)).toBeTruthy();
    expect(screen.queryByText(sv.invoice_action.paid_option)).toBeNull();
    expect(screen.queryByText(sv.invoice_action.to_pay)).toBeNull();
  });

  it("thanks a customer whose answer another tab already sent, and shows any other failure", async () => {
    let answer = json({ error: "FAILED" }, 500);
    await open({}, () => answer);
    fireEvent.click(await screen.findByText(sv.invoice_action.paid_option));
    const send = screen.getByRole("button", { name: sv.invoice_action.send });
    fireEvent.click(send);
    expect(
      await screen.findByText(sv.invoice_action.error_default),
    ).toBeTruthy();
    answer = json({ error: "ALREADY_ANSWERED" }, 409);
    fireEvent.click(send);
    expect(await screen.findByText(sv.invoice_action.thanks)).toBeTruthy();
  });

  it("shows an invalid link when the token is refused", async () => {
    vi.spyOn(InvoiceActionRoute, "useParams").mockReturnValue({ token: "bad" });
    respond({
      "/invoices/reminders/action": () => json({ error: "LINK_INVALID" }, 404),
    });
    await renderPage(InvoiceActionRoute.options.component);
    expect(await screen.findByText("Länken är ogiltig")).toBeTruthy();
    expect(
      screen.getByText("Kontrollera att du öppnade hela länken från mejlet."),
    ).toBeTruthy();
  });
});
