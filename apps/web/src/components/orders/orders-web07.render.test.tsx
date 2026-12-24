// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import BulkOrderBookingDialog from "@/components/orders/BulkOrderBookingDialog";
import CreateInvoiceFromOrderDialog from "@/components/orders/CreateInvoiceFromOrderDialog";
import MarkOrderBookedDialog from "@/components/orders/MarkOrderBookedDialog";
import OrderBookingDialog from "@/components/orders/OrderBookingDialog";
import { PaymentMethodMappingForm } from "@/components/orders/PaymentMethodMappingForm";
import CreateInvoiceDialog from "@/components/sales-orders/CreateInvoiceDialog";
import RegisterDeliveryDialog from "@/components/sales-orders/RegisterDeliveryDialog";
import SalesOrderForm from "@/components/sales-orders/SalesOrderForm";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import type {
  Customer,
  SalesOrder,
  SalesOrderItem,
  WebshopOrder,
  WebshopStoreSettings,
} from "@/types";

/**
 * invoicing.web.07 (Accounted has no test of these eight components at the pin): each mounts and writes the body
 * Accounted's fetch sent, through the API paths minus /api. The sweep's skip rules and the single dialog's prefill run
 * on the web copy of webshops' booking-lines (its own Accounted test is booking-lines.test.ts).
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const toastMock = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));

const router = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  refresh: vi.fn(),
}));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));

const company = vi.hoisted(() => ({ role: "owner" as string }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company: { id: "c" }, role: company.role }),
}));

const openApiFile = vi.hoisted(() => vi.fn(async () => ({ ok: true })));
vi.mock("@/lib/bookkeeping/api-file", () => ({ openApiFile }));

const journalForm = vi.hoisted(() => ({
  props: null as null | Record<string, unknown>,
}));
vi.mock("@/components/bookkeeping/JournalEntryForm", () => ({
  default: (props: Record<string, unknown>) => {
    journalForm.props = props;
    return <div data-testid="journal-entry-form" />;
  },
}));

const historyBack = vi.hoisted(() => vi.fn());
vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    useRouter: () => ({ history: { back: historyBack } }),
    Link: ({ to, children }: { to: string; children: ReactNode }) => (
      <a href={to}>{children}</a>
    ),
  };
});

const CUSTOMER = vi.hoisted(
  () =>
    ({
      id: "22222222-2222-4222-8222-222222222222",
      name: "Kund AB",
      customer_type: "swedish_business",
      vat_number_validated: false,
      country: "SE",
      language: "sv",
    }) as unknown as Customer,
);
vi.mock("@/lib/reference-data/hooks", () => ({
  useCustomers: () => ({
    customers: [CUSTOMER],
    isLoading: false,
    error: null,
  }),
  useArticles: () => ({ articles: [], isLoading: false, error: null }),
  useCompanySettings: () => ({
    settings: { dimensions_enabled: false },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

type Route = (init?: { method?: string; body?: string }) => Response;
let routes: Record<string, Route> = {};

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function calls(path: string): Array<{ method?: string; body?: string }> {
  return apiFetch.mock.calls
    .filter((call) => String(call[0]) === path)
    .map((call) => call[1] ?? {});
}

function sentBody(path: string, index = 0): Record<string, unknown> {
  return JSON.parse(String(calls(path)[index]?.body));
}

function renderSv(node: ReactNode) {
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <TooltipProvider>{node}</TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  routes = {};
  company.role = "owner";
  openApiFile.mockClear();
  apiFetch.mockReset();
  toastMock.mockReset();
  router.push.mockReset();
  historyBack.mockReset();
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string; body?: string }) => {
      const route = routes[path];
      return route ? route(init) : json({ error: "not in this test" }, 404);
    },
  );
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
  Element.prototype.scrollIntoView ??= () => {};
  Element.prototype.hasPointerCapture ??= () => false;
  Element.prototype.releasePointerCapture ??= () => {};
});

afterEach(cleanup);

function makeOrder(overrides: Partial<WebshopOrder>): WebshopOrder {
  return {
    id: "order-1",
    company_id: "c",
    user_id: "u",
    platform: "woocommerce",
    store_scope: "shop.example.se",
    store_label: null,
    connection_id: null,
    row_type: "order",
    parent_order_id: null,
    external_id: "woo_shop_order_1",
    platform_order_id: "1",
    order_number: "1001",
    status: "completed",
    is_paid: true,
    order_date: "2026-10-10",
    paid_date: "2026-10-10",
    currency: "SEK",
    total: 500,
    total_tax: 100,
    total_sek: 500,
    exchange_rate: 1,
    vat_breakdown: [{ rate: 25, net: 400, tax: 100 }],
    line_items: [
      { name: "Mugg", quantity: 2, total: 400, total_tax: 100, vat_rate: 25 },
    ],
    customer_name: "Anna Andersson",
    customer_company: null,
    customer_email: "anna@example.se",
    customer_orgnr: null,
    customer_country: "SE",
    customer_address_line1: null,
    customer_address_line2: null,
    customer_postal_code: null,
    customer_city: null,
    ships_nothing: false,
    payment_method: "swish",
    payment_method_title: "Swish",
    gateway_reference: null,
    refunded_total: 0,
    journal_entry_id: null,
    invoice_id: null,
    legacy_transaction_id: null,
    remote_changed_after_freeze: false,
    manually_booked_at: null,
    manually_booked_by: null,
    manually_booked_journal_entry_id: null,
    manually_voided: false,
    created_at: "2026-10-10T10:00:00Z",
    updated_at: "2026-10-10T10:00:00Z",
    ...overrides,
  };
}

const SETTINGS: WebshopStoreSettings = {
  id: "s1",
  company_id: "c",
  user_id: "u",
  platform: "woocommerce",
  store_scope: "shop.example.se",
  payment_method_account_map: {
    swish: { mode: "book", account: "1930" },
    faktura: { mode: "invoice" },
  },
  country_account_rules: [],
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z",
};

describe("BulkOrderBookingDialog", () => {
  const bookable = makeOrder({ id: "o-ok", order_number: "1001" });
  const missing = makeOrder({
    id: "o-missing",
    order_number: "1002",
    vat_breakdown: [],
  });
  const foreignRate = makeOrder({
    id: "o-rate",
    order_number: "1003",
    vat_breakdown: [{ rate: 19, net: 100, tax: 19 }],
  });
  const invoiceMode = makeOrder({
    id: "o-invoice",
    order_number: "1004",
    payment_method: "faktura",
  });

  function renderBulk(onBooked = vi.fn(), onOpenChange = vi.fn()) {
    renderSv(
      <BulkOrderBookingDialog
        open
        onOpenChange={onOpenChange}
        orders={[bookable, missing, foreignRate, invoiceMode]}
        settingsFor={() => SETTINGS}
        onBooked={onBooked}
      />,
    );
    return { onBooked, onOpenChange };
  }

  it("skips the orders the server would refuse and sends only the bookable ones with no overrides", async () => {
    routes["/webshop-orders/bulk-book"] = () =>
      json({ data: { results: [], booked_count: 1, failed_count: 0 } });
    const { onBooked, onOpenChange } = renderBulk();

    expect(
      screen.getByText(
        "Hoppas över (saknar momsuppdelning, bokför enskilt): 1002",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Hoppas över (momssats som inte är svensk, bokför enskilt): 1003",
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Hoppas över (fakturaflöde enligt butiksinställningarna): 1004",
      ),
    ).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Bokför 1 order" }));
    await waitFor(() => expect(onBooked).toHaveBeenCalled());
    expect(sentBody("/webshop-orders/bulk-book")).toEqual({
      order_ids: ["o-ok"],
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("sends the override account and only the revenue accounts that differ from the defaults", async () => {
    routes["/webshop-orders/bulk-book"] = () =>
      json({
        data: {
          results: [
            {
              order_id: "o-ok",
              order_number: "1001",
              success: false,
              error: { code: "X", message: "Perioden är låst" },
            },
          ],
          booked_count: 0,
          failed_count: 1,
        },
      });
    const { onBooked, onOpenChange } = renderBulk();

    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Bokför alla mot samma betalkonto",
      }),
    );
    const account = screen.getByLabelText("Betalkonto") as HTMLInputElement;
    expect(account.value).toBe("1930");
    fireEvent.change(account, { target: { value: "1931" } });

    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Välj intäktskonton (bokföringsmall)",
      }),
    );
    const revenue = screen.getByLabelText(
      "Intäktskonto för 25 % moms",
    ) as HTMLInputElement;
    expect(revenue.value).toBe("3001");
    fireEvent.change(revenue, { target: { value: "3010" } });

    fireEvent.click(screen.getByRole("button", { name: "Bokför 1 order" }));
    await waitFor(() => expect(onBooked).toHaveBeenCalled());
    expect(sentBody("/webshop-orders/bulk-book")).toEqual({
      order_ids: ["o-ok"],
      payment_account: "1931",
      revenue_accounts: { "25": "3010" },
    });
    // Partial failure keeps the dialog open on the per-order report.
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect(await screen.findByText("Perioden är låst")).toBeTruthy();
  });

  it("routes Shopify orders on the store's country rules: abroad on their own accounts, uncovered and unknown ones skipped", async () => {
    routes["/webshop-orders/bulk-book"] = () =>
      json({ data: { results: [], booked_count: 2, failed_count: 0 } });
    const shopify = (overrides: Partial<WebshopOrder>) =>
      makeOrder({ platform: "shopify", ...overrides });
    renderSv(
      <BulkOrderBookingDialog
        open
        onOpenChange={vi.fn()}
        orders={[
          shopify({ id: "o-se", order_number: "2001" }),
          shopify({
            id: "o-de",
            order_number: "2002",
            customer_country: "DE",
            vat_breakdown: [{ rate: 19, net: 100, tax: 19 }],
          }),
          shopify({
            id: "o-no",
            order_number: "2003",
            customer_country: "NO",
          }),
          shopify({
            id: "o-unknown",
            order_number: "2004",
            customer_country: null,
          }),
        ]}
        settingsFor={() => ({
          ...SETTINGS,
          platform: "shopify",
          country_account_rules: [
            {
              country: "EU",
              vat_rate: null,
              mode: "accounts",
              revenue_account: "3106",
              vat_account: "2670",
            },
            {
              country: "SE",
              vat_rate: 25,
              mode: "swedish",
              revenue_account: "3011",
            },
          ],
        })}
        onBooked={vi.fn()}
      />,
    );

    expect(screen.getByText("Konton per land")).toBeTruthy();
    expect(screen.getByText("Tyskland").parentElement?.textContent).toContain(
      "3106 / 2670",
    );
    expect(screen.getByText("Sverige").parentElement?.textContent).toContain(
      "3011 med svensk moms",
    );
    // Both bookable orders sit on a rule's own account: no templated rate is left.
    expect(screen.queryByText("Försäljning 25 % moms")).toBeNull();
    expect(
      screen.getByText(/Hoppas över \(land utan valda konton.*: 2003$/),
    ).toBeTruthy();
    expect(
      screen.getByText(
        "Hoppas över (leveransland saknas, bokför enskilt): 2004",
      ),
    ).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /^Bokför 2 / }));
    await waitFor(() =>
      expect(sentBody("/webshop-orders/bulk-book")).toEqual({
        order_ids: ["o-se", "o-de"],
      }),
    );
  });
});

describe("CreateInvoiceFromOrderDialog", () => {
  it("posts an empty body and opens the created draft", async () => {
    routes["/webshop-orders/order-1/create-invoice"] = () =>
      json({ invoice_id: "inv-9" }, 201);
    const onCreated = vi.fn();
    renderSv(
      <CreateInvoiceFromOrderDialog
        open
        onOpenChange={vi.fn()}
        order={makeOrder({})}
        onCreated={onCreated}
      />,
    );
    expect(screen.getAllByText("Anna Andersson").length).toBeGreaterThan(0);
    fireEvent.click(screen.getByRole("button", { name: "Skapa utkast" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(sentBody("/webshop-orders/order-1/create-invoice")).toEqual({});
    expect(router.push).toHaveBeenCalledWith("/invoices/inv-9");
  });
});

describe("MarkOrderBookedDialog", () => {
  it("lists posted entries in the ±45 day window and links the picked one", async () => {
    const listPath =
      "/bookkeeping/journal-entries?status=posted&exclude_draft=true&limit=30&sort_by=date_desc&date_from=2026-08-26&date_to=2026-11-24";
    routes[listPath] = () =>
      json({
        data: [
          {
            id: "je-1",
            entry_date: "2026-10-11",
            description: "Swish order 1001",
            voucher_series: "A",
            voucher_number: 12,
            lines: [{ debit_amount: "500" }, { debit_amount: 0 }],
          },
        ],
      });
    routes["/webshop-orders/order-1/mark-booked"] = () =>
      json({ data: { id: "order-1" } });
    const onMarked = vi.fn();
    renderSv(
      <MarkOrderBookedDialog
        open
        onOpenChange={vi.fn()}
        order={makeOrder({})}
        onMarked={onMarked}
      />,
    );
    const candidate = await screen.findByRole("radio");
    expect(candidate.textContent).toContain("Swish order 1001");
    fireEvent.click(candidate);
    fireEvent.click(
      screen.getByRole("button", { name: "Markera som bokförd" }),
    );
    await waitFor(() => expect(onMarked).toHaveBeenCalled());
    expect(sentBody("/webshop-orders/order-1/mark-booked")).toEqual({
      journal_entry_id: "je-1",
    });
  });
});

describe("MarkOrderBookedDialog's failed read", () => {
  it("says the candidates could not be read, with a retry, instead of none found", async () => {
    let failing = true;
    apiFetch.mockImplementation(async (path: string) =>
      path.startsWith("/bookkeeping/journal-entries?") && !failing
        ? json({ data: [] })
        : json({ error: "nere" }, 500),
    );
    renderSv(
      <MarkOrderBookedDialog
        open
        onOpenChange={vi.fn()}
        order={makeOrder({})}
        onMarked={vi.fn()}
      />,
    );
    const retry = await screen.findByRole("button", { name: "Försök igen" });
    expect(screen.queryByText(sv.webshop_orders.mark_link_empty)).toBeNull();
    failing = false;
    fireEvent.click(retry);
    expect(
      await screen.findByText(sv.webshop_orders.mark_link_empty),
    ).toBeTruthy();
  });
});

describe("OrderBookingDialog", () => {
  it("blocks booking while the exchange rate is unresolved", () => {
    renderSv(
      <OrderBookingDialog
        open
        onOpenChange={vi.fn()}
        order={makeOrder({ currency: "EUR", total_sek: null })}
        storeSettings={SETTINGS}
        onBooked={vi.fn()}
        onSettingsSaved={vi.fn()}
      />,
    );
    expect(
      screen.getByText(
        "Växelkursen för orderns valuta har inte kunnat hämtas ännu. Försök igen om en stund.",
      ),
    ).toBeTruthy();
  });

  it("prefills the mapped account and the SEK lines, warns on foreign VAT and refuses a malformed account", () => {
    journalForm.props = null;
    renderSv(
      <OrderBookingDialog
        open
        onOpenChange={vi.fn()}
        order={makeOrder({
          currency: "EUR",
          total_sek: 5500,
          exchange_rate: 11,
        })}
        storeSettings={SETTINGS}
        onBooked={vi.fn()}
        onSettingsSaved={vi.fn()}
      />,
    );
    expect(
      screen.getByText(/Ordern är i utländsk valuta med moms/),
    ).toBeTruthy();
    const account = screen.getByLabelText("Betalkonto") as HTMLInputElement;
    expect(account.value).toBe("1930");
    const formProps = journalForm.props as Record<string, unknown> | null;
    expect(formProps?.submitUrl).toBe("/webshop-orders/order-1/book");
    expect(formProps?.initialDescription).toBe("Order 1001 (Swish)");
    expect(formProps?.initialLines).toEqual([
      {
        account_number: "1930",
        debit_amount: "5500.00",
        credit_amount: "",
        line_description: "Order 1001 (Swish)",
        currency: "EUR",
        amount_in_currency: 500,
        exchange_rate: 11,
      },
      {
        account_number: "3001",
        debit_amount: "",
        credit_amount: "4400.00",
        line_description: "Order 1001 (Swish)",
        currency: "EUR",
        amount_in_currency: 400,
        exchange_rate: 11,
      },
      {
        account_number: "2611",
        debit_amount: "",
        credit_amount: "1100.00",
        line_description: "Order 1001 (Swish)",
        currency: "EUR",
        amount_in_currency: 100,
        exchange_rate: 11,
      },
    ]);
    fireEvent.change(account, { target: { value: "19" } });
    expect(
      screen.getByText("Ange ett fyrsiffrigt kontonummer, t.ex. 1930."),
    ).toBeTruthy();
    expect(screen.queryByTestId("journal-entry-form")).toBeNull();
  });
});

describe("OrderBookingDialog's orderunderlag", () => {
  function renderDialog(overrides: Partial<WebshopOrder> = {}) {
    const onBooked = vi.fn();
    const onOpenChange = vi.fn();
    journalForm.props = null;
    renderSv(
      <OrderBookingDialog
        open
        onOpenChange={onOpenChange}
        order={makeOrder(overrides)}
        storeSettings={SETTINGS}
        onBooked={onBooked}
        onSettingsSaved={vi.fn()}
      />,
    );
    const book = (answer: Record<string, unknown>) => {
      const { onEntryCreated } = journalForm.props as unknown as {
        onEntryCreated: (id: string, booked: Record<string, unknown>) => void;
      };
      act(() => onEntryCreated("je-1", answer));
    };
    return { onBooked, onOpenChange, book };
  }

  it("names the destination country and previews the PDF through the API", () => {
    renderDialog({ customer_country: "DE" });
    expect(screen.getByText(/Land: Tyskland/)).toBeTruthy();
    fireEvent.click(screen.getByRole("link", { name: "Förhandsgranska" }));
    expect(openApiFile).toHaveBeenCalledWith(
      "/webshop-orders/order-1/underlag",
      { newTab: true },
    );
  });

  it("warns that the prefill leaves out a VAT breakdown gap it cannot place", () => {
    renderDialog({
      total: 600,
      total_sek: 600,
      vat_breakdown: [
        { rate: 25, net: 200, tax: 50 },
        { rate: 12, net: 100, tax: 12 },
      ],
    });
    expect(screen.getByText(/skiljer sig från momsuppdelningen/)).toBeTruthy();
  });

  it("closes over a booking whose underlag was archived", () => {
    const { onBooked, book } = renderDialog();
    book({ underlag_archived: true });
    expect(onBooked).toHaveBeenCalledTimes(1);
  });

  it("stays open on a retry when the underlag is missing, shows a refusal, and closes once it is attached", async () => {
    const { onBooked, book } = renderDialog();
    let attempt = 0;
    routes["/webshop-orders/order-1/underlag"] = () =>
      ++attempt === 1 ? json({ error: "Kunde inte" }, 500) : json({ data: {} });
    book({ underlag_archived: false });
    expect(onBooked).not.toHaveBeenCalled();
    expect(screen.getByText("Ordern är bokförd.")).toBeTruthy();
    expect(
      screen
        .getByRole("link", { name: "Öppna verifikat" })
        .getAttribute("href"),
    ).toBe("/bookkeeping/je-1");
    fireEvent.click(screen.getByRole("button", { name: "Försök igen" }));
    await screen.findByRole("alert");
    expect(onBooked).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole("button", { name: "Försök igen" }));
    await waitFor(() => expect(onBooked).toHaveBeenCalledTimes(1));
    expect(calls("/webshop-orders/order-1/underlag")[1]?.method).toBe("POST");
    expect(toastMock).toHaveBeenCalledWith({
      title: "Orderunderlaget är bifogat verifikatet",
    });
  });

  it("refreshes the list when the booked dialog is closed without the underlag", () => {
    const { onBooked, onOpenChange, book } = renderDialog();
    book({ underlag_archived: false });
    fireEvent.keyDown(document.activeElement ?? document.body, {
      key: "Escape",
    });
    expect(onBooked).toHaveBeenCalledTimes(1);
    expect(onOpenChange).not.toHaveBeenCalled();
  });
});

describe("PaymentMethodMappingForm", () => {
  it("derives the methods from the store's orders and locks a viewer's save", async () => {
    company.role = "viewer";
    routes[
      "/webshop-orders?platform=woocommerce&store_scope=shop.example.se&limit=200"
    ] = () =>
      json({
        data: [
          makeOrder({
            status: "needs_review",
            payment_method_title: "Dricks ingår: bokför manuellt",
          }),
          makeOrder({}),
        ],
      });
    routes[
      "/webshop-orders/settings?platform=woocommerce&store_scope=shop.example.se"
    ] = () => json({ data: [] });
    renderSv(
      <PaymentMethodMappingForm
        platform="woocommerce"
        storeScope="shop.example.se"
      />,
    );
    fireEvent.change(await screen.findByLabelText("Hantering för Swish"), {
      target: { value: "invoice" },
    });
    const save = screen.getByRole("button", {
      name: "Spara",
    }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    expect(save.title).toBe(sv.common.viewer_disabled_tooltip);
  });

  it("loads the store's map and saves the edited draft", async () => {
    routes[
      "/webshop-orders/settings?platform=woocommerce&store_scope=shop.example.se"
    ] = () => json({ data: [SETTINGS] });
    routes["/webshop-orders/settings"] = (init) =>
      json({
        data: {
          ...SETTINGS,
          payment_method_account_map: JSON.parse(String(init?.body))
            .payment_method_account_map,
        },
      });
    renderSv(
      <PaymentMethodMappingForm
        platform="woocommerce"
        storeScope="shop.example.se"
        methods={[{ method: "swish", title: "Swish" }]}
      />,
    );
    const mode = (await screen.findByLabelText(
      "Hantering för Swish",
    )) as HTMLSelectElement;
    expect(mode.value).toBe("book");
    fireEvent.change(mode, { target: { value: "invoice" } });
    fireEvent.click(screen.getByRole("button", { name: "Spara" }));
    await waitFor(() =>
      expect(calls("/webshop-orders/settings")).toHaveLength(1),
    );
    expect(sentBody("/webshop-orders/settings")).toEqual({
      platform: "woocommerce",
      store_scope: "shop.example.se",
      payment_method_account_map: {
        swish: { mode: "invoice" },
        faktura: { mode: "invoice" },
      },
    });
  });
});

function makeItem(overrides: Partial<SalesOrderItem>): SalesOrderItem {
  return {
    id: "soi-1",
    company_id: "c",
    sales_order_id: "so-1",
    sort_order: 0,
    line_type: "product",
    description: "Stol",
    quantity: 10,
    delivered_qty: 4,
    unit: "st",
    unit_price: 100,
    discount_percent: 0,
    vat_rate: 25,
    line_total: 1000,
    article_id: null,
    revenue_account: null,
    dimensions: {},
    created_at: "2026-10-01T00:00:00Z",
    updated_at: "2026-10-01T00:00:00Z",
    invoiced_qty: 1,
    remaining_qty: 9,
    ...overrides,
  };
}

const SALES_ORDER = {
  id: "so-1",
  company_id: "c",
  user_id: "u",
  customer_id: CUSTOMER.id,
  order_number: "OR-3",
  status: "confirmed",
  source_invoice_id: null,
  order_date: "2026-10-01",
  requested_delivery_date: null,
  last_delivery_date: null,
  currency: "SEK",
  subtotal: 1000,
  vat_amount: 250,
  total: 1250,
  your_reference: null,
  our_reference: null,
  notes: null,
  default_dimensions: {},
  confirmed_at: null,
  completed_at: null,
  cancelled_at: null,
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z",
  items: [
    makeItem({}),
    makeItem({
      id: "soi-text",
      sort_order: 1,
      line_type: "text",
      description: "Leveransvillkor",
    }),
  ],
} as SalesOrder;

describe("sales-orders CreateInvoiceDialog", () => {
  it("sends the delivered-not-invoiced picks and hands the order back", async () => {
    routes["/sales-orders/so-1/create-invoice"] = () =>
      json(
        {
          data: { invoice: { id: "inv-2" }, order: SALES_ORDER },
          invoice_id: "inv-2",
        },
        201,
      );
    const onCreated = vi.fn();
    renderSv(
      <CreateInvoiceDialog
        open
        onOpenChange={vi.fn()}
        order={SALES_ORDER}
        onCreated={onCreated}
      />,
    );
    const qty = (await screen.findByLabelText(
      "Fakturera: Stol",
    )) as HTMLInputElement;
    expect(qty.value).toBe("9");
    fireEvent.click(
      screen.getByRole("button", { name: "Levererat ej fakturerat" }),
    );
    expect(qty.value).toBe("3");
    fireEvent.change(qty, { target: { value: "2.5" } });
    fireEvent.click(screen.getByRole("button", { name: "Skapa faktura" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(sentBody("/sales-orders/so-1/create-invoice")).toEqual({
      lines: [{ sales_order_item_id: "soi-1", quantity: 2.5 }],
    });
    expect(onCreated).toHaveBeenCalledWith(SALES_ORDER, "inv-2");
  });
});

describe("RegisterDeliveryDialog", () => {
  it("sends cumulative quantities, reading a decimal and clamping a negative to 0", async () => {
    routes["/sales-orders/so-1/deliver"] = () => json({ data: SALES_ORDER });
    const onRegistered = vi.fn();
    const order = {
      ...SALES_ORDER,
      items: [
        makeItem({}),
        makeItem({ id: "soi-2", sort_order: 2, description: "Bord" }),
      ],
    } as SalesOrder;
    renderSv(
      <RegisterDeliveryDialog
        open
        onOpenChange={vi.fn()}
        order={order}
        onRegistered={onRegistered}
      />,
    );
    const stol = (await screen.findByLabelText(
      "Levererat: Stol",
    )) as HTMLInputElement;
    expect(stol.value).toBe("4");
    fireEvent.change(stol, { target: { value: "5.5" } });
    fireEvent.change(screen.getByLabelText("Levererat: Bord"), {
      target: { value: "-2" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Registrera" }));
    await waitFor(() => expect(onRegistered).toHaveBeenCalledWith(SALES_ORDER));
    const body = sentBody("/sales-orders/so-1/deliver");
    expect(body.lines).toEqual([
      { sales_order_item_id: "soi-1", delivered_qty: 5.5 },
      { sales_order_item_id: "soi-2", delivered_qty: 0 },
    ]);
  });
});

describe("SalesOrderForm", () => {
  it("refuses a submit without a customer", async () => {
    renderSv(<SalesOrderForm mode="create" />);
    fireEvent.click(screen.getByRole("button", { name: "Skapa kundorder" }));
    expect(await screen.findByText("Välj en kund")).toBeTruthy();
    expect(
      screen.getByText("Lägg till minst en orderrad med beskrivning"),
    ).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("PATCHes an edited order with its line ids and opens it", async () => {
    routes["/sales-orders/so-1"] = () => json({ data: SALES_ORDER });
    renderSv(<SalesOrderForm mode="edit" initial={SALES_ORDER} />);
    fireEvent.click(screen.getByRole("button", { name: "Spara ändringar" }));
    await waitFor(() =>
      expect(router.push).toHaveBeenCalledWith("/sales-orders/so-1"),
    );
    expect(calls("/sales-orders/so-1")[0]?.method).toBe("PATCH");
    const body = sentBody("/sales-orders/so-1");
    expect(body.customer_id).toBe(CUSTOMER.id);
    expect(body.items).toEqual([
      {
        id: "soi-1",
        line_type: "product",
        description: "Stol",
        quantity: 10,
        unit: "st",
        unit_price: 100,
        discount_percent: null,
        vat_rate: 25,
        article_id: null,
        revenue_account: null,
      },
      {
        id: "soi-text",
        line_type: "text",
        description: "Leveransvillkor",
        quantity: 0,
        unit: "",
        unit_price: 0,
        discount_percent: null,
        vat_rate: 0,
        article_id: null,
        revenue_account: null,
      },
    ]);
  });

  it("cancel goes back in history", () => {
    renderSv(<SalesOrderForm mode="create" />);
    fireEvent.click(screen.getByRole("button", { name: "Avbryt" }));
    expect(historyBack).toHaveBeenCalled();
  });
});
