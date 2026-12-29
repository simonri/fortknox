// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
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
  waitFor,
} from "@testing-library/react";
import { type ComponentType, Suspense } from "react";
import { createTranslator, IntlProvider } from "use-intl";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import type {
  PanelRequestOptions,
  PanelRequestResult,
} from "@/lib/browser/panel-request";
import { getSettingsPanel } from "@/lib/extensions/settings-panel-registry";
import sv from "@/messages/sv.json";

// The Shopify, Stripe, WooCommerce and Zettle settings panels (webshops.web.01), rendered through the registry the
// import page reads. Accounted had no test of the components but the source pins in payment-mapping-panels.test.ts;
// these pin what each panel adds to FeedConnectorPanel: its connect call, its notes and its extras.

const { toastMock, panelRequest, saveSettings, updateSettings, company } =
  vi.hoisted(() => ({
    toastMock: vi.fn(),
    panelRequest: vi.fn(),
    saveSettings: vi.fn(),
    updateSettings: vi.fn(),
    company: { settings: null as Record<string, unknown> | null },
  }));

vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: toastMock }),
  toast: toastMock,
}));
vi.mock("@/lib/browser/panel-request", () => ({
  panelRequest,
  serverErrorMessage: vi.fn(),
}));
vi.mock("@/components/orders/PaymentMethodMappingForm", () => ({
  PaymentMethodMappingForm: (p: { platform: string; storeScope: string }) => (
    <p>{`methods ${p.platform} ${p.storeScope}`}</p>
  ),
}));
vi.mock("@/components/orders/CountryAccountRulesForm", () => ({
  CountryAccountRulesForm: (p: { platform: string; storeScope: string }) => (
    <p>{`countries ${p.platform} ${p.storeScope}`}</p>
  ),
}));
vi.mock("@/components/settings/use-save-settings", () => ({
  useSaveSettings: () => saveSettings,
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({
    settings: company.settings,
    isLoading: false,
    updateSettings,
  }),
}));

const text = createTranslator({ locale: "sv", messages: sv });

type Answer = PanelRequestResult<unknown>;

const refused: Answer = {
  ok: false,
  reason: "server",
  status: 409,
  message: "Butiken är redan ansluten.",
};

const base = {
  id: "conn-1",
  status: "active",
  currency: "SEK",
  error_message: null,
  connected_at: "2026-11-01T10:00:00Z",
  transaction_sync_enabled: true,
};
const shopify = {
  ...base,
  shop_domain: "minbutik.myshopify.com",
  shop_name: "Min butik",
  last_order_synced_at: null,
};
const stripe = {
  ...base,
  stripe_account_id: "acct_1",
  livemode: true,
  display_name: null,
  last_event_created_at: null,
  last_balance_txn_synced_at: null,
};
const woo = {
  ...base,
  store_url: "https://minbutik.se/shop",
  store_name: "Min butik",
  last_order_synced_at: null,
};
const zettle = {
  ...base,
  organization_uuid: "org-1",
  organization_name: "Kassan",
  last_order_synced_at: null,
};

/** Answers by the route's last segment; a segment left out fails the test. */
function answer(answers: Record<string, Answer | unknown>) {
  panelRequest.mockImplementation(async (options: PanelRequestOptions) => {
    const route = new URL(options.url).pathname.split("/").pop()!;
    if (!(route in answers)) throw new Error(`unexpected ${options.url}`);
    const found = answers[route] as Answer;
    return found && typeof found === "object" && "ok" in found
      ? found
      : { ok: true, data: found };
  });
}

function callsTo(route: string): PanelRequestOptions[] {
  return panelRequest.mock.calls
    .map(([options]) => options as PanelRequestOptions)
    .filter((o) => new URL(o.url).pathname === route);
}

async function renderPanel(id: string, search = "") {
  const Panel = getSettingsPanel(id) as ComponentType;
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => (
        <Suspense fallback={null}>
          <Panel />
        </Suspense>
      ),
    }),
    history: createMemoryHistory({
      initialEntries: [`/import?mode=${id}${search}`],
    }),
  });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <IntlProvider locale="sv" messages={sv}>
        <RouterProvider router={router} />
      </IntlProvider>
    </QueryClientProvider>,
  );
  await act(() => router.load());
}

function type(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

function button(name: string): HTMLButtonElement {
  return screen.getByRole("button", { name });
}

/** A same-document URL, so jsdom really navigates to it. */
const landing = (hash: string) => `${window.location.origin}/#${hash}`;

// The first import of each lazy panel transforms its module graph, which can outlast findBy's second.
beforeAll(async () => {
  await Promise.all([
    import("./shopify/components/ShopifySettingsPanel"),
    import("./stripe/components/StripeSettingsPanel"),
    import("./woocommerce/components/WooCommerceSettingsPanel"),
    import("./zettle/components/ZettleSettingsPanel"),
  ]);
}, 60_000);

beforeEach(() => {
  company.settings = { invoice_payment_links_enabled: false };
  window.location.hash = "";
});

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("Shopify settings panel", () => {
  const fill = async () => {
    await screen.findByLabelText(sv.shopify.shop_domain_label);
    expect(button(sv.shopify.connect).disabled).toBe(true);
    type(sv.shopify.shop_domain_label, "minbutik.myshopify.com");
    type(sv.shopify.client_id_label, "id-1");
    type(sv.shopify.client_secret_label, "secret-1");
    fireEvent.click(button(sv.shopify.connect));
  };

  it("connects with the app's credentials, clears them and reads the status again", async () => {
    answer({
      status: { configured: true, connection: null },
      connect: { success: true },
    });
    await renderPanel("shopify");
    await fill();
    await waitFor(() =>
      expect(callsTo("/extensions/ext/shopify/status")).toHaveLength(2),
    );
    const [connect] = callsTo("/extensions/ext/shopify/connect");
    expect(connect!.body).toEqual({
      shop_domain: "minbutik.myshopify.com",
      client_id: "id-1",
      client_secret: "secret-1",
    });
    expect(connect!.timeoutMs).toBe(120_000);
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.shopify.connected_toast_title,
      description: sv.shopify.connected_toast_description,
    });
    const value = (label: string) =>
      (screen.getByLabelText(label) as HTMLInputElement).value;
    expect(value(sv.shopify.client_id_label)).toBe("");
    expect(value(sv.shopify.client_secret_label)).toBe("");
    expect(value(sv.shopify.shop_domain_label)).toBe("minbutik.myshopify.com");
  });

  it("says why a connect was refused and keeps the credentials", async () => {
    answer({
      status: { configured: true, connection: null },
      connect: refused,
    });
    await renderPanel("shopify");
    await fill();
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith({
        title: sv.feed_connector.connect_failed_title,
        description: "Butiken är redan ansluten.",
        variant: "destructive",
      }),
    );
    expect(callsTo("/extensions/ext/shopify/status")).toHaveLength(1);
    expect(
      (
        screen.getByLabelText(
          sv.shopify.client_secret_label,
        ) as HTMLInputElement
      ).value,
    ).toBe("secret-1");
  });

  it("keys the mapping and country forms by the shop domain, on an active store only", async () => {
    answer({ status: { configured: true, connection: shopify } });
    await renderPanel("shopify");
    expect(
      await screen.findByText("methods shopify minbutik.myshopify.com"),
    ).toBeTruthy();
    expect(
      screen.getByText("countries shopify minbutik.myshopify.com"),
    ).toBeTruthy();
    expect(screen.getByText("Min butik")).toBeTruthy();
    cleanup();

    answer({
      status: {
        configured: true,
        connection: { ...shopify, status: "error", shop_name: null },
      },
    });
    await renderPanel("shopify");
    expect(await screen.findByText("minbutik.myshopify.com")).toBeTruthy();
    expect(screen.queryByText(/^(methods|countries) /)).toBeNull();
  });

  it("notes that the store withholds shipping countries once a sync says so", async () => {
    answer({
      status: { configured: true, connection: shopify },
      sync: {
        transactions: {
          fetched: 2,
          inserted: 2,
          shippingCountryWithheld: true,
        },
      },
    });
    await renderPanel("shopify");
    const sync = await screen.findByText(sv.feed_connector.sync_now);
    expect(screen.queryByText(sv.shopify.shipping_country_withheld)).toBeNull();
    fireEvent.click(sync);
    expect(
      await screen.findByText(sv.shopify.shipping_country_withheld),
    ).toBeTruthy();
  });
});

describe("Stripe settings panel", () => {
  it("sends the merchant to Stripe Connect", async () => {
    answer({
      status: { configured: true, connection: null },
      connect: { url: landing("stripe-connect") },
    });
    await renderPanel("stripe");
    fireEvent.click(
      await screen.findByRole("button", { name: sv.settings_payments.connect }),
    );
    await waitFor(() => expect(window.location.hash).toBe("#stripe-connect"));
    const [connect] = callsTo("/extensions/ext/stripe/connect");
    expect(connect!.body).toBeUndefined();
    expect(toastMock).not.toHaveBeenCalled();
  });

  it("gives the generic sentence for an answer without a url", async () => {
    answer({ status: { configured: true, connection: null }, connect: {} });
    await renderPanel("stripe");
    fireEvent.click(
      await screen.findByRole("button", { name: sv.settings_payments.connect }),
    );
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith({
        title: sv.feed_connector.connect_failed_title,
        description: sv.settings_payments.error_generic,
        variant: "destructive",
      }),
    );
  });

  it.each([
    [
      "account_already_connected",
      sv.settings_payments.error_account_already_connected,
    ],
    ["access_denied", sv.settings_payments.error_access_denied],
    ["invalid_state", sv.settings_payments.error_generic],
    ["Stripe says no", "Stripe says no"],
  ])("tells the callback's %s in words", async (code, sentence) => {
    answer({ status: { configured: true, connection: null } });
    await renderPanel("stripe", `&stripe_error=${encodeURIComponent(code)}`);
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ description: sentence }),
      ),
    );
  });

  it("marks a test-mode account and names an account without a display name by its id", async () => {
    answer({
      status: { configured: true, connection: { ...stripe, livemode: false } },
    });
    await renderPanel("stripe");
    expect(await screen.findByText("acct_1")).toBeTruthy();
    expect(screen.getByText(sv.settings_payments.test_mode)).toBeTruthy();
    cleanup();

    answer({ status: { configured: true, connection: stripe } });
    await renderPanel("stripe");
    expect(await screen.findByText("acct_1")).toBeTruthy();
    expect(screen.queryByText(sv.settings_payments.test_mode)).toBeNull();
  });

  it("adds the sentence on foreign-currency payments to the sync toast", async () => {
    answer({
      status: { configured: true, connection: stripe },
      sync: { transactions: { fetched: 3, imported: 1, foreignCurrency: 2 } },
    });
    await renderPanel("stripe");
    fireEvent.click(await screen.findByText(sv.feed_connector.sync_now));
    await waitFor(() => expect(toastMock).toHaveBeenCalledTimes(1));
    expect(toastMock.mock.calls[0]![0].description).toContain(
      text("settings_payments.sync_foreign_currency", { count: 2 }),
    );
  });

  it("turns invoice payment links on from the connected card", async () => {
    answer({ status: { configured: true, connection: stripe } });
    saveSettings.mockResolvedValue(true);
    await renderPanel("stripe");
    const toggle = await screen.findByRole("switch", {
      name: sv.settings_payments.invoice_links_title,
    });
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(
      screen.getByText(sv.settings_payments.invoice_links_off),
    ).toBeTruthy();
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(updateSettings).toHaveBeenCalledWith({
        invoice_payment_links_enabled: true,
      }),
    );
    expect(saveSettings).toHaveBeenCalledWith(
      { invoice_payment_links_enabled: true },
      { failedTitle: sv.settings_payments.invoice_links_save_failed },
    );
  });

  it("leaves the invoice-link switch as it was when the save fails", async () => {
    answer({ status: { configured: true, connection: stripe } });
    company.settings = { invoice_payment_links_enabled: true };
    saveSettings.mockResolvedValue(false);
    await renderPanel("stripe");
    const toggle = (await screen.findByRole("switch", {
      name: sv.settings_payments.invoice_links_title,
    })) as HTMLButtonElement;
    expect(
      screen.getByText(sv.settings_payments.invoice_links_on),
    ).toBeTruthy();
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(saveSettings).toHaveBeenCalledWith(
        { invoice_payment_links_enabled: false },
        expect.anything(),
      ),
    );
    await waitFor(() => expect(toggle.disabled).toBe(false));
    expect(updateSettings).not.toHaveBeenCalled();
  });

  it("disables the invoice-link switch while the settings are unread", async () => {
    answer({ status: { configured: true, connection: stripe } });
    company.settings = null;
    await renderPanel("stripe");
    const toggle = (await screen.findByRole("switch", {
      name: sv.settings_payments.invoice_links_title,
    })) as HTMLButtonElement;
    expect(toggle.disabled).toBe(true);
    expect(
      screen.queryByText(sv.settings_payments.invoice_links_off),
    ).toBeNull();
  });
});

describe("WooCommerce settings panel", () => {
  const none = { configured: true, connection: null, connections: [] };
  const one = (extra: object) => ({
    configured: true,
    connections: [{ ...woo, ...extra }],
  });

  it("starts the store's own authorization handshake", async () => {
    answer({ status: none, connect: { url: landing("wc-auth") } });
    await renderPanel("woocommerce");
    await screen.findByLabelText(sv.woocommerce.store_url_label);
    expect(button(sv.woocommerce.connect).disabled).toBe(true);
    type(sv.woocommerce.store_url_label, "https://minbutik.se");
    fireEvent.click(button(sv.woocommerce.connect));
    await waitFor(() => expect(window.location.hash).toBe("#wc-auth"));
    const [connect] = callsTo("/extensions/ext/woocommerce/connect");
    expect(connect!.body).toEqual({ store_url: "https://minbutik.se" });
    expect(connect!.timeoutMs).toBe(120_000);
  });

  it("connects with pasted REST keys and closes the form", async () => {
    answer({ status: none, "manual-connect": { success: true } });
    await renderPanel("woocommerce");
    fireEvent.click(await screen.findByText(sv.woocommerce.manual_toggle));
    type(sv.woocommerce.store_url_label, "https://minbutik.se");
    type(sv.woocommerce.consumer_key_label, "ck_1");
    expect(button(sv.woocommerce.manual_connect).disabled).toBe(true);
    type(sv.woocommerce.consumer_secret_label, "cs_1");
    fireEvent.click(button(sv.woocommerce.manual_connect));
    await waitFor(() =>
      expect(callsTo("/extensions/ext/woocommerce/status")).toHaveLength(2),
    );
    expect(
      callsTo("/extensions/ext/woocommerce/manual-connect")[0]!.body,
    ).toEqual({
      store_url: "https://minbutik.se",
      consumer_key: "ck_1",
      consumer_secret: "cs_1",
    });
    expect(
      screen.queryByLabelText(sv.woocommerce.consumer_key_label),
    ).toBeNull();
  });

  it("keeps the connect controls open beside a connected store, mapped by its address without https", async () => {
    answer({ status: one({}) });
    await renderPanel("woocommerce");
    expect(
      await screen.findByText("methods woocommerce minbutik.se/shop"),
    ).toBeTruthy();
    expect(screen.getByText(sv.woocommerce.add_store)).toBeTruthy();
    expect(screen.queryByText(sv.woocommerce.proof_title)).toBeNull();
  });

  it("proves a pending store with the key's last characters", async () => {
    answer({
      status: one({ status: "pending" }),
      "verify-store": { success: true },
    });
    await renderPanel("woocommerce");
    const label = text("woocommerce.proof_label", { count: 7 });
    await screen.findByLabelText(label);
    expect(screen.queryByText(/^methods /)).toBeNull();
    type(label, "   ");
    expect(button(sv.woocommerce.proof_submit).disabled).toBe(true);
    type(label, "abc1234");
    fireEvent.click(button(sv.woocommerce.proof_submit));
    await waitFor(() =>
      expect(callsTo("/extensions/ext/woocommerce/status")).toHaveLength(2),
    );
    expect(
      callsTo("/extensions/ext/woocommerce/verify-store")[0]!.body,
    ).toEqual({ connection_id: "conn-1", key_suffix: "abc1234" });
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.woocommerce.connected_toast_title,
      description: sv.woocommerce.connected_toast_description,
    });
  });

  it("reads the status again after a refused proof: the attempt may be closed", async () => {
    answer({ status: one({ status: "pending" }), "verify-store": refused });
    await renderPanel("woocommerce");
    const label = text("woocommerce.proof_label", { count: 7 });
    await screen.findByLabelText(label);
    type(label, "abc1234");
    fireEvent.click(button(sv.woocommerce.proof_submit));
    await waitFor(() =>
      expect(callsTo("/extensions/ext/woocommerce/status")).toHaveLength(2),
    );
    expect(toastMock).toHaveBeenCalledWith({
      title: sv.feed_connector.connect_failed_title,
      description: "Butiken är redan ansluten.",
      variant: "destructive",
    });
  });

  it("lists the orders a sync skipped for their currency, and how many more there are", async () => {
    answer({
      status: one({
        skipped_currency_orders: {
          count: 5,
          orders: [
            { order_id: 1, order_number: "1042", order_date: "2026-08-01" },
            { order_id: 2, order_number: "1043", order_date: null },
          ],
        },
      }),
    });
    await renderPanel("woocommerce");
    expect(
      await screen.findByText(
        `${text("woocommerce.skipped_orders_list", {
          orders: "#1042 (2026-08-01), #1043",
        })} ${text("woocommerce.skipped_orders_more", { count: 3 })}`,
      ),
    ).toBeTruthy();
    expect(
      screen.getByText(text("woocommerce.skipped_orders_attn", { count: 5 })),
    ).toBeTruthy();
  });

  it("adds the sentence on unusable currencies to the sync toast", async () => {
    answer({
      status: one({}),
      sync: { transactions: { fetched: 3, inserted: 1, unknownCurrency: 2 } },
    });
    await renderPanel("woocommerce");
    fireEvent.click(await screen.findByText(sv.feed_connector.sync_now));
    await waitFor(() => expect(toastMock).toHaveBeenCalledTimes(1));
    expect(toastMock.mock.calls[0]![0].description).toContain(
      text("woocommerce.sync_unknown_currency", { count: 2 }),
    );
  });

  it.each([
    ["denied", sv.woocommerce.error_denied],
    ["wrong_user", sv.woocommerce.error_wrong_user],
    ["expired", sv.woocommerce.error_expired],
    ["conflict", sv.woocommerce.error_conflict],
    ["anything_else", sv.woocommerce.error_generic],
  ])("tells the callback's %s in words", async (code, sentence) => {
    answer({ status: none });
    await renderPanel("woocommerce", `&woocommerce_error=${code}`);
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith(
        expect.objectContaining({ description: sentence }),
      ),
    );
  });
});

describe("Zettle settings panel", () => {
  it("sends the merchant to Zettle's login", async () => {
    answer({
      status: { configured: true, connection: null },
      connect: { url: landing("zettle-oauth") },
    });
    await renderPanel("zettle");
    fireEvent.click(
      await screen.findByRole("button", { name: sv.zettle.connect }),
    );
    await waitFor(() => expect(window.location.hash).toBe("#zettle-oauth"));
    expect(callsTo("/extensions/ext/zettle/connect")[0]!.timeoutMs).toBe(
      30_000,
    );
  });

  it("says why a connect was refused", async () => {
    answer({
      status: { configured: true, connection: null },
      connect: refused,
    });
    await renderPanel("zettle");
    fireEvent.click(
      await screen.findByRole("button", { name: sv.zettle.connect }),
    );
    await waitFor(() =>
      expect(toastMock).toHaveBeenCalledWith({
        title: sv.feed_connector.connect_failed_title,
        description: "Butiken är redan ansluten.",
        variant: "destructive",
      }),
    );
  });

  it("keys the mapping form by the organization, on an active connection only", async () => {
    answer({ status: { configured: true, connection: zettle } });
    await renderPanel("zettle");
    expect(await screen.findByText("methods zettle org-1")).toBeTruthy();
    expect(screen.getByText("Kassan")).toBeTruthy();
    cleanup();

    answer({
      status: {
        configured: true,
        connection: { ...zettle, status: "revoked", organization_name: null },
      },
    });
    await renderPanel("zettle");
    expect(await screen.findByText("org-1")).toBeTruthy();
    expect(screen.queryByText(/^methods /)).toBeNull();
  });
});
