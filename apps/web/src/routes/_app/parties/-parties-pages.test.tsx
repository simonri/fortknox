// @vitest-environment jsdom

import { QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  type RouteComponent,
  RouterProvider,
} from "@tanstack/react-router";
import {
  cleanup,
  configure,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { registerReferenceQueryClient } from "@/lib/reference-data/invalidate";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as CustomerRoute } from "@/routes/_app/customers/$id";
import { Route as CustomersRoute } from "@/routes/_app/customers/index";
import { Route as PartiesRoute } from "@/routes/_app/parties/index";
import { Route as SupplierRoute } from "@/routes/_app/suppliers/$id";
import { Route as SuppliersRoute } from "@/routes/_app/suppliers/index";

/** parties.delta.01 (no Accounted test renders these pages): the states the f55bc8614 pin gave the customer and
 * supplier registers, their record pages and the counterpart list, against the API mocked at apiFetch. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const push = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push, replace: vi.fn(), refresh: vi.fn() }),
}));
const noParams = vi.hoisted(() => new URLSearchParams());
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => noParams,
  usePathname: () => "/customers",
}));
const membership = vi.hoisted(() => ({ role: "owner" }));
vi.mock("@/contexts/CompanyContext", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/contexts/CompanyContext")>();
  const value = () => ({
    company: { id: "c1", name: "Testbolaget AB", entity_type: "aktiebolag" },
    role: membership.role,
    companies: [],
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [],
  });
  return { ...actual, useCompany: value, useCompanyOptional: value };
});
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));

const customer = (overrides: Record<string, unknown> = {}) => ({
  id: "k1",
  name: "Exempel Bygg AB",
  customer_type: "swedish_business",
  customer_number: null,
  email: "faktura@exempel.test",
  org_number: "5566778899",
  personal_number: null,
  city: "Stockholm",
  country: "SE",
  default_payment_terms: 30,
  invoices: [],
  ...overrides,
});
const supplier = (overrides: Record<string, unknown> = {}) => ({
  id: "l1",
  name: "Kontorsvaror AB",
  supplier_type: "swedish_business",
  email: "info@kontor.test",
  org_number: "5599887766",
  bankgiro: "5050-1055",
  default_payment_terms: 30,
  default_currency: "SEK",
  ...overrides,
});

// The forms are lazy imports, which a loaded machine transforms slower than the 1 s default.
configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const answers: Record<string, () => Response> = {};
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const requests = () =>
  apiFetch.mock.calls.map(
    ([path, init]) => `${init?.method ?? "GET"} ${path}`,
  ) as string[];

function mount(component: RouteComponent, url: string) {
  const client = makeQueryClient();
  registerReferenceQueryClient(client);
  const router = createRouter({
    routeTree: createRootRoute({ component }),
    history: createMemoryHistory({ initialEntries: [url] }),
    defaultNotFoundComponent: component,
  });
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <QueryClientProvider client={client}>
        <RouterProvider router={router as never} />
      </QueryClientProvider>
    </IntlProvider>,
  );
}
const retryIn = (title: HTMLElement) =>
  fireEvent.click(
    title.closest("section")?.querySelector("button") as HTMLButtonElement,
  );

beforeEach(() => {
  membership.role = "owner";
  for (const key of Object.keys(answers)) delete answers[key];
  answers["GET /invoices/autogiro/mandates"] = () =>
    json({ data: { enabled: false, settings_ready: false, mandates: [] } });
  apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
    const key = `${init?.method ?? "GET"} ${path.split("?")[0]}`;
    return answers[key]?.() ?? json({ data: [] });
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

const registers = [
  {
    what: "customer",
    page: CustomersRoute.options.component as RouteComponent,
    path: "/customers",
    row: customer,
    odd: {
      id: "x2",
      name: "Privat Person",
      customer_type: "individual",
      org_number: null,
    },
    oddLabel: sv.customers.type_individual,
    normalLabel: sv.customers.type_swedish_business,
    copy: sv.customers,
    create: sv.customers.new_customer,
    empty: sv.empty.preset_customers_title,
    formId: "create-customer-form",
    form: sv.form_customer,
  },
  {
    what: "supplier",
    page: SuppliersRoute.options.component as RouteComponent,
    path: "/suppliers",
    row: supplier,
    odd: { id: "x2", name: "Euro Parts", supplier_type: "eu_business" },
    oddLabel: sv.suppliers.type_eu_business,
    normalLabel: sv.suppliers.type_swedish_business,
    copy: sv.suppliers,
    create: sv.suppliers.new_supplier,
    empty: sv.suppliers.empty_title,
    formId: "create-supplier-form",
    form: sv.form_supplier,
  },
];

describe.each(registers)("$what register", (r) => {
  const get = `GET ${r.path}`;

  it("names only the type that differs from the register's most common one", async () => {
    const rows = [r.row(), r.row({ id: "x1", name: "Andra" }), r.row(r.odd)];
    answers[get] = () => json({ data: rows });
    mount(r.page, r.path);
    const odd = (await screen.findByText(r.odd.name)).closest("tr");
    expect(odd?.textContent).toContain(r.oddLabel);
    expect(screen.queryByText(r.normalLabel)).toBeNull();
  });

  it("says a failed first load in place of the rows and retries", async () => {
    let failing = true;
    answers[get] = () => (failing ? json({}, 500) : json({ data: [r.row()] }));
    mount(r.page, r.path);
    const title = await screen.findByText(r.copy.load_failed_title);
    failing = false;
    retryIn(title);
    expect(await screen.findByText(r.row().name)).toBeTruthy();
  });

  it("clears a search that found nothing", async () => {
    answers[get] = () => json({ data: [r.row()] });
    mount(r.page, r.path);
    await screen.findByText(r.row().name);
    fireEvent.change(screen.getByPlaceholderText(r.copy.search_placeholder), {
      target: { value: "zzz" },
    });
    expect(screen.queryByText(r.row().name)).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: sv.common.clear_search }),
    );
    expect(await screen.findByText(r.row().name)).toBeTruthy();
  });

  it("keeps the drawer open with the reason when the save is refused, and closes it when it goes through", async () => {
    mount(r.page, r.path);
    await screen.findByText(r.empty);
    fireEvent.click(screen.getAllByRole("button", { name: r.create })[0]);
    const name = await screen.findByLabelText(
      new RegExp(`^${r.form.name_label.replace(/[^\p{L}]+$/u, "")}`),
    );
    const submit = screen.getByRole("button", { name: r.copy.create_submit });
    expect(submit.getAttribute("form")).toBe(r.formId);
    // The form leaves its own submit row to the drawer.
    expect(
      screen.queryByRole("button", { name: r.form.submit_save }),
    ).toBeNull();
    const form = document.getElementById(r.formId) as HTMLFormElement;
    fireEvent.change(name, { target: { value: "Nykomlingen" } });

    // A gateway's HTML page: no JSON to read, and still a sentence and no endless spinner.
    answers[`POST ${r.path}`] = () => new Response("<html>", { status: 502 });
    fireEvent.submit(form);
    await waitFor(() => expect(requests()).toContain(`POST ${r.path}`));
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(document.getElementById(r.formId)).toBeTruthy();

    answers[`POST ${r.path}`] = () => json({ data: r.row() });
    answers[get] = () => json({ data: [r.row({ name: "Nykomlingen" })] });
    fireEvent.submit(form);
    await waitFor(() => expect(document.getElementById(r.formId)).toBeNull());
    expect(await screen.findByText("Nykomlingen")).toBeTruthy();
  });

  it("offers a viewer no way to create", async () => {
    membership.role = "viewer";
    mount(r.page, r.path);
    await screen.findByText(r.empty);
    const buttons = screen.getAllByRole("button", { name: r.create });
    expect(buttons).toHaveLength(1);
    expect((buttons[0] as HTMLButtonElement).disabled).toBe(true);
  });
});

describe("customer page", () => {
  const page = CustomerRoute.options.component as RouteComponent;
  beforeEach(() => {
    vi.spyOn(CustomerRoute, "useParams").mockReturnValue({
      id: "k1",
    } as never);
  });
  const invoice = (overrides: Record<string, unknown>) => ({
    id: "i1",
    invoice_number: "1001",
    external_invoice_number: null,
    invoice_date: "2026-01-01",
    due_date: "2026-01-31",
    status: "sent",
    total: 1000,
    currency: "SEK",
    ore_rounding: null,
    remaining_amount: 1000,
    paid_at: null,
    document_type: "invoice",
    credited_invoice_id: null,
    is_self_billed: false,
    quote_status: null,
    valid_until: null,
    ...overrides,
  });

  it("tells a customer that does not exist from one that could not be read", async () => {
    answers["GET /customers/k1"] = () => json({}, 404);
    mount(page, "/customers/k1");
    expect(await screen.findByText(sv.customer_detail.not_found)).toBeTruthy();
    expect(screen.queryByText(sv.customer_detail.load_failed_title)).toBeNull();
  });

  it("offers a retry when the read failed", async () => {
    let failing = true;
    answers["GET /customers/k1"] = () =>
      failing ? json({}, 500) : json({ data: customer() });
    mount(page, "/customers/k1");
    const title = await screen.findByText(sv.customer_detail.load_failed_title);
    failing = false;
    retryIn(title);
    expect(
      await screen.findByRole("heading", { name: "Exempel Bygg AB" }),
    ).toBeTruthy();
  });

  it("reads an invoice past its due date as overdue and a credit note as a credit, whatever their stored status", async () => {
    answers["GET /customers/k1"] = () =>
      json({
        data: customer({
          invoice_send_way: "kivra",
          invoice_marking: "PO-7",
          invoices: [
            invoice({}),
            invoice({
              id: "i2",
              invoice_number: "1002",
              total: -200,
              credited_invoice_id: "i1",
            }),
          ],
        }),
      });
    mount(page, "/customers/k1");
    const late = (await screen.findByText("1001")).closest("a") as HTMLElement;
    expect(late.textContent).toMatch(/Förfallen \d+ dgr/);
    expect(late.getAttribute("href")).toBe("/invoices/i1");
    const credit = screen.getByText("1002").closest("a") as HTMLElement;
    expect(within(credit).getByText(sv.invoices.badge_credit)).toBeTruthy();
    expect(screen.getByText("Kivra")).toBeTruthy();
    expect(screen.getByText("PO-7")).toBeTruthy();
  });

  it("opens the edit form on the card read again by its id, and saves it", async () => {
    answers["GET /customers/k1"] = () => json({ data: customer() });
    answers["PATCH /customers/k1"] = () => json({ data: customer() });
    mount(page, "/customers/k1");
    fireEvent.click(
      await screen.findByRole("button", { name: sv.customer_detail.edit }),
    );
    const dialog = await screen.findByRole("dialog");
    const field = await within(dialog).findByDisplayValue("Exempel Bygg AB");
    fireEvent.submit(field.closest("form") as HTMLFormElement);
    await waitFor(() => expect(requests()).toContain("PATCH /customers/k1"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("merges a duplicate into the card after a dry run, with an undo on the toast", async () => {
    answers["GET /customers/k1"] = () => json({ data: customer() });
    answers["GET /customers"] = () =>
      json({ data: [customer(), customer({ id: "k2", name: "Exempel Byg" })] });
    const result = {
      survivor: { customer_id: "k1", name: "Exempel Bygg AB" },
      merged: [{ customer_id: "k2", name: "Exempel Byg", merge_id: "m1" }],
      totals: {
        invoices: 3,
        sales_orders: 0,
        recurring_invoice_schedules: 0,
        deadlines: 0,
      },
    };
    answers["POST /customers/merge"] = () => json({ data: result });
    mount(page, "/customers/k1");
    fireEvent.click(
      await screen.findByRole("button", { name: sv.customer_detail.merge }),
    );
    const other = await screen.findByLabelText(
      sv.customer_detail.merge_other_label,
    );
    await waitFor(() =>
      expect((other as HTMLInputElement).disabled).toBe(false),
    );
    fireEvent.focus(other);
    fireEvent.change(other, { target: { value: "Exempel Byg" } });
    const option = await screen.findAllByRole("option");
    fireEvent.mouseDown(option[0]);
    fireEvent.click(option[0]);
    const confirm = screen.getByRole("button", {
      name: sv.customer_detail.merge_confirm,
    }) as HTMLButtonElement;
    await waitFor(() => expect(confirm.disabled).toBe(false));
    fireEvent.click(confirm);
    await waitFor(() => expect(toast).toHaveBeenCalled());
    const bodies = apiFetch.mock.calls
      .filter(([path]) => path === "/customers/merge")
      .map(([, init]) => JSON.parse(init.body));
    expect(bodies).toEqual([
      {
        survivor_customer_id: "k1",
        merged_customer_ids: ["k2"],
        dry_run: true,
      },
      {
        survivor_customer_id: "k1",
        merged_customer_ids: ["k2"],
        dry_run: false,
      },
    ]);
    toast.mock.calls[0][0].action.props.onClick();
    await waitFor(() =>
      expect(requests()).toContain("POST /customers/merge/undo"),
    );
  });

  it("says why a customer could not be deleted", async () => {
    answers["GET /customers/k1"] = () => json({ data: customer() });
    answers["DELETE /customers/k1"] = () =>
      json(
        {
          error: {
            code: "CUSTOMER_HAS_INVOICES",
            message: "Kunden har fakturor.",
            message_en: "The customer has invoices.",
          },
        },
        409,
      );
    mount(page, "/customers/k1");
    fireEvent.click(
      await screen.findByRole("button", { name: sv.customer_detail.delete }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: sv.customer_detail.delete_confirm_label,
      }),
    );
    await waitFor(() =>
      expect(toast.mock.calls[0]?.[0].description).toMatch(
        /^Kunden har fakturor/,
      ),
    );
    expect(push).not.toHaveBeenCalled();
  });
});

describe("supplier page", () => {
  const page = SupplierRoute.options.component as RouteComponent;
  beforeEach(() => {
    vi.spyOn(SupplierRoute, "useParams").mockReturnValue({
      id: "l1",
    } as never);
  });
  const invoice = (overrides: Record<string, unknown> = {}) => ({
    id: "s1",
    supplier_invoice_number: "F-77",
    due_date: "2999-01-31",
    status: "registered",
    total: 500,
    remaining_amount: 500,
    currency: "SEK",
    is_credit_note: false,
    ...overrides,
  });

  it("tells a supplier that does not exist from one that could not be read", async () => {
    answers["GET /suppliers/l1"] = () => json({}, 404);
    mount(page, "/suppliers/l1");
    expect(await screen.findByText(sv.supplier_detail.not_found)).toBeTruthy();
  });

  it("never says there are no invoices when their list could not be read", async () => {
    let failing = true;
    answers["GET /suppliers/l1"] = () => json({ data: supplier() });
    answers["GET /supplier-invoices"] = () =>
      failing ? json({}, 500) : json({ data: [invoice()] });
    mount(page, "/suppliers/l1");
    const title = await screen.findByText(
      sv.supplier_detail.invoices_load_failed,
    );
    expect(screen.queryByText(sv.supplier_detail.no_invoices)).toBeNull();
    failing = false;
    retryIn(title);
    expect(await screen.findByText("F-77")).toBeTruthy();
    expect(requests()).toContain(
      "GET /supplier-invoices?status=all&supplier_id=l1",
    );
  });

  const attestPolicy = (enabled: boolean) => () =>
    json({ data: { policy: { enabled } } });

  it("reads a registered invoice as registered under an attest policy", async () => {
    answers["GET /suppliers/l1"] = () => json({ data: supplier() });
    answers["GET /supplier-invoices/attest-policy"] = attestPolicy(true);
    answers["GET /supplier-invoices"] = () => json({ data: [invoice()] });
    mount(page, "/suppliers/l1");
    const row = (await screen.findByText("F-77")).closest("a");
    await waitFor(() =>
      expect(row?.textContent).toContain(
        sv.supplier_invoices.status_registered,
      ),
    );
    expect(row?.textContent).not.toContain(
      sv.supplier_invoices.status_registered_to_pay,
    );
  });

  it("reads a registered invoice as to pay without an attest policy, and marks one a payment covers", async () => {
    answers["GET /suppliers/l1"] = () => json({ data: supplier() });
    answers["GET /supplier-invoices/attest-policy"] = attestPolicy(false);
    answers["GET /supplier-invoices"] = () =>
      json({
        data: [
          invoice(),
          invoice({
            id: "s2",
            supplier_invoice_number: "F-78",
            open_payment: {
              batch: null,
              payment_order: {
                id: "o1",
                status: "draft",
                created_at: "2026-12-01T00:00:00Z",
                provider_status: null,
                provider_error_code: null,
              },
            },
          }),
        ],
      });
    mount(page, "/suppliers/l1");
    const plain = (await screen.findByText("F-77")).closest("a");
    expect(plain?.textContent).toContain(
      sv.supplier_invoices.status_registered_to_pay,
    );
    const unsigned = sv.supplier_invoices.bank_payment_unsigned_chip;
    expect(plain?.textContent).not.toContain(unsigned);
    expect(screen.getByText("F-78").closest("a")?.textContent).toContain(
      unsigned,
    );
  });

  it("starts the edit form from every stored field, so a save clears none", async () => {
    const stored = supplier({
      clearing_number: "8327",
      account_number: "1234567",
    });
    answers["GET /suppliers/l1"] = () => json({ data: stored });
    answers["PUT /suppliers/l1"] = () => json({ data: stored });
    mount(page, "/suppliers/l1");
    fireEvent.click(
      await screen.findByRole("button", { name: sv.supplier_detail.edit }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByDisplayValue("8327")).toBeTruthy();
    expect(within(dialog).getByDisplayValue("1234567")).toBeTruthy();
  });
});

describe("counterpart list", () => {
  const page = PartiesRoute.options.component as RouteComponent;
  const list = { rows: [], counts: { unnamedTransactions: 0 } };

  it("says a failed first load and retries", async () => {
    let failing = true;
    answers["GET /parties/list"] = () =>
      failing ? json({}, 500) : json({ data: list });
    mount(page, "/parties");
    const title = await screen.findByText(sv.parties.cp_load_failed);
    failing = false;
    retryIn(title);
    expect(await screen.findByText(sv.parties.cp_empty_12m_title)).toBeTruthy();
  });

  it("offers the whole history when the last 12 months are empty", async () => {
    answers["GET /parties/list"] = () => json({ data: list });
    mount(page, "/parties");
    fireEvent.click(await screen.findByText(sv.parties.cp_empty_show_all));
    expect(await screen.findByText(sv.parties.cp_empty_title)).toBeTruthy();
    expect(requests()).toContain("GET /parties/list?period=all");
  });

  it("shows the reason of a refused action", async () => {
    answers["GET /parties/list"] = () =>
      json({
        data: {
          counts: { unnamedTransactions: 0 },
          rows: [
            {
              id: "p1",
              partyId: "p1",
              name: "Kaffebaren",
              what: null,
              kind: "company",
              rail: null,
              country: null,
              logoDomain: null,
              status: "suggested",
              roles: [],
              defaultRoles: [],
              orgNumber: null,
              account: null,
              accountName: null,
              count: 1,
              inSek: 0,
              outSek: 50,
              lastSeen: "2026-12-01",
              aliasKeys: ["a"],
              statsSource: "bank",
              reason: null,
              rhythm: null,
              source: null,
            },
          ],
        },
      });
    answers["POST /parties/promote"] = () =>
      json(
        {
          error: {
            code: "FORBIDDEN",
            message: "Du får inte göra det.",
            message_en: "Not allowed.",
          },
        },
        403,
      );
    mount(page, "/parties");
    fireEvent.keyDown(
      (await screen.findAllByRole("button", { name: "Kaffebaren" })).find(
        (b) => b.getAttribute("aria-haspopup") === "menu",
      ) as HTMLElement,
      { key: "Enter" },
    );
    fireEvent.click(
      await screen.findByRole("menuitem", {
        name: sv.parties.cp_menu_promote_supplier,
      }),
    );
    await waitFor(() =>
      expect(toast.mock.calls[0]?.[0].title).toBe("Du får inte göra det."),
    );
  });
});
