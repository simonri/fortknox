// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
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
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as OrdersRoute } from "@/routes/_app/orders/index";

/**
 * invoicing.delta.02 (no Accounted test renders this page): the webshop order list at the f55bc8614 pin. A verifikat a
 * storno released leaves its order to book, an order the store cancelled offers the void instead of the booking, and
 * the selection is the shared one.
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
  usePathname: () => "/orders",
}));
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    // Spreads the rest: a menu's item link is a menuitem only through the props Radix hands it.
    Link: ({ to, children, ...rest }: { to: string; children: ReactNode }) => (
      <a href={to} {...rest}>
        {children}
      </a>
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

const PAID = {
  id: "w1",
  platform: "woocommerce",
  store_scope: "butik.se",
  store_label: "Butiken",
  row_type: "order",
  order_number: "1001",
  status: "completed",
  is_paid: true,
  order_date: "2026-10-01",
  paid_date: "2026-10-02",
  currency: "SEK",
  total: 500,
  total_tax: 100,
  total_sek: 500,
  exchange_rate: 1,
  vat_breakdown: [],
  line_items: [],
  customer_name: "Anna Andersson",
  customer_company: null,
  customer_email: "anna@example.se",
  customer_orgnr: null,
  customer_country: "NO",
  payment_method: "swish",
  payment_method_title: "Swish",
  refunded_total: 0,
  journal_entry_id: null,
  invoice_id: null,
  legacy_transaction_id: null,
  remote_changed_after_freeze: false,
  manually_booked_at: null,
  manually_booked_journal_entry_id: null,
  manually_voided: false,
};

const list = (...rows: Array<Record<string, unknown>>) =>
  json({
    data: rows.map((row) => ({ ...PAID, ...row })),
    count: rows.length,
    stores: [],
  });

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

const t = sv.webshop_orders;

async function rowMenu(number: string) {
  fireEvent.pointerDown(
    screen.getByRole("button", {
      name: t.row_menu_aria.replace("{number}", number),
    }),
    { button: 0, ctrlKey: false },
  );
  const menu = await screen.findByRole("menu");
  return within(menu)
    .getAllByRole("menuitem")
    .map((item) => item.textContent);
}

describe("/orders", () => {
  it("books a paid order from the row and offers the invoices in its menu", async () => {
    respond({ "/webshop-orders?": () => list({}) });
    await renderPage(OrdersRoute.options.component);
    expect(await screen.findByText("1001")).toBeTruthy();
    expect(screen.getByText(t.status_to_book)).toBeTruthy();
    expect(screen.getByText("NO").getAttribute("title")).toBe("Norge");
    expect(screen.getByRole("button", { name: t.action_book })).toBeTruthy();
    expect(await rowMenu("1001")).toEqual([
      t.action_create_invoice,
      t.action_create_cash_invoice,
      t.action_mark_booked,
    ]);
  });

  it("reads an order whose verifikat a storno released as not booked, and never invoices it", async () => {
    respond({
      "/webshop-orders?": () =>
        list({ journal_entry_id: "je-1", booking_released: true }),
    });
    await renderPage(OrdersRoute.options.component);
    expect(await screen.findByText(t.status_to_book)).toBeTruthy();
    expect(screen.getByRole("button", { name: t.action_book })).toBeTruthy();
    const items = await rowMenu("1001");
    expect(items).toContain(t.action_open_entry);
    expect(items).not.toContain(t.action_create_invoice);
  });

  it("voids an order the store cancelled without a refund, and leaves it out of the bulk selection", async () => {
    respond({
      "/webshop-orders?": () => list({ status: "cancelled" }),
      "/webshop-orders/w1/mark-booked": () => json({ data: {} }),
    });
    await renderPage(OrdersRoute.options.component);
    expect(await screen.findByText(t.status_cancelled)).toBeTruthy();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("button", { name: t.action_book })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: t.action_void }));
    await waitFor(() =>
      expect(apiFetch).toHaveBeenCalledWith("/webshop-orders/w1/mark-booked", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ voided: true }),
      }),
    );
  });

  it("selects bookable rows for the bulk booking", async () => {
    respond({
      "/webshop-orders?": () =>
        list({}, { id: "w2", order_number: "1002", invoice_id: "f1" }),
    });
    await renderPage(OrdersRoute.options.component);
    await screen.findByText("1002");
    const boxes = screen.getAllByRole("checkbox", { name: /1001|1002/ });
    expect(boxes).toHaveLength(1);
    fireEvent.click(boxes[0]);
    expect(boxes[0].getAttribute("aria-checked")).toBe("true");
  });

  it("shows a failed load as a failure with a retry, not as no orders", async () => {
    respond({ "/webshop-orders?": () => json({ error: "x" }, 500) });
    await renderPage(OrdersRoute.options.component);
    expect(await screen.findByText(t.load_failed_title)).toBeTruthy();
    expect(screen.queryByText(t.empty_title)).toBeNull();
    respond({ "/webshop-orders?": () => list({}) });
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText("1001")).toBeTruthy();
  });
});
