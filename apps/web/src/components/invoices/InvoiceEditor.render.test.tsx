// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import InvoiceEditor, {
  type InvoiceForEdit,
} from "@/components/invoices/InvoiceEditor";
import type { InvoiceCopyInitial } from "@/lib/invoices/copy-invoice";
import { makeCompanySettings, makeInvoice } from "@/lib/invoices/test-helpers";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import type { CompanySettings, Customer } from "@/types";

/**
 * invoicing.web.04 (Accounted has no render test of the editor; its source-shape test is
 * entry-row-pointer-targets.test.ts): the editor mounts in its create and edit modes, and its two Fortknox-only reads
 * go to the routes that replace the supabase-js queries (GET /invoices/count, GET /invoices/deduction-history). With the
 * company's settings loaded it prints the payment summary from the web copies of the payment libs, and the send
 * confirm shows the verifikation POST /invoices/editor/voucher-preview proposes for the form's rows, with the
 * periodiseringar it answers. ?intent=issue_paid opens the kontantfaktura confirm on the draft, with its voucher from
 * POST /invoices/editor/cash-voucher-preview.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));

const router = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  refresh: vi.fn(),
}));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));
const url = vi.hoisted(() => ({ search: "" }));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(url.search),
  usePathname: () => "/invoices/new",
}));

const CUSTOMER = vi.hoisted(
  () =>
    ({
      id: "22222222-2222-4222-8222-222222222222",
      company_id: "11111111-1111-4111-8111-111111111111",
      name: "Kund AB",
      customer_type: "individual",
      country: "SE",
      email: "kund@example.se",
      default_payment_terms: 30,
    }) as unknown as Customer,
);

const ACCOUNTS = vi.hoisted(() =>
  [
    ["1510", "Kundfordringar"],
    ["1910", "Kassa"],
    ["1930", "Företagskonto"],
  ].map(([account_number, account_name]) => ({
    id: account_number,
    account_number,
    account_name,
    is_active: true,
  })),
);

const settingsState = vi.hoisted(() => ({
  settings: null as CompanySettings | null,
}));

vi.mock("@/lib/reference-data/hooks", () => ({
  useCustomers: () => ({
    customers: [CUSTOMER],
    isLoading: false,
    error: null,
  }),
  useCompanySettings: () => ({
    settings: settingsState.settings,
    updateSettings: vi.fn(),
    refetch: vi.fn(),
  }),
  useFiscalPeriods: () => ({ periods: [] }),
  useArticles: () => ({ articles: [] }),
  useAccounts: () => ({ accounts: ACCOUNTS, isLoading: false }),
  useCashAccounts: () => ({ cashAccounts: [] }),
  useDimensions: () => ({ dimensions: [] }),
  usePaymentBankLedger: () => "1930",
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
    useCapability: () => true,
  };
});

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function requested(): string[] {
  return apiFetch.mock.calls.map((call) => String(call[0]));
}

function renderEditor(node: ReactNode) {
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <TooltipProvider>{node}</TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  settingsState.settings = null;
  url.search = "";
  router.replace.mockReset();
  apiFetch.mockReset();
  apiFetch.mockImplementation(async (path: string) => {
    if (path === "/invoices/count") return json({ data: { count: 0 } });
    if (path.startsWith("/invoices/next-number"))
      return json({ data: { preview: "1001" } });
    if (path.startsWith("/invoices/deduction-history"))
      return json({ data: [] });
    if (path === "/cash-accounts/payee-defaults")
      return json({ data: { accounts: [], defaults: [] } });
    return json({ error: "not in this test" }, 500);
  });
  window.matchMedia ??= ((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia;
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
  Element.prototype.scrollIntoView ??= () => {};
});

afterEach(cleanup);

describe("InvoiceEditor", () => {
  it("mounts a new invoice and reads the company's invoice count through GET /invoices/count", async () => {
    renderEditor(<InvoiceEditor mode="create" />);

    expect(
      (await screen.findAllByText(sv.invoice_editor.title_invoice)).length,
    ).toBeGreaterThan(0);
    await waitFor(() => expect(requested()).toContain("/invoices/count"));
    expect(requested()).toContain(
      "/invoices/next-number?document_type=invoice",
    );
    expect(
      requested().some((path) =>
        path.startsWith("/invoices/deduction-history"),
      ),
    ).toBe(false);
  });

  it("opens a new offert when the list asked for one", async () => {
    renderEditor(<InvoiceEditor mode="create" initialDocumentType="quote" />);
    expect(
      (await screen.findAllByText(sv.invoice_editor.title_quote)).length,
    ).toBeGreaterThan(0);
  });

  it("reads the customer's issued deduction invoices for a draft with a customer", async () => {
    const draft = {
      ...makeInvoice({
        status: "draft",
        invoice_number: null,
        customer_id: CUSTOMER.id,
        invoice_date: "2026-05-01",
        due_date: "2026-05-31",
      }),
      items: [],
    } as unknown as InvoiceForEdit;

    renderEditor(<InvoiceEditor mode="edit" initial={draft} />);

    await waitFor(() =>
      expect(requested()).toContain(
        `/invoices/deduction-history?customer_id=${CUSTOMER.id}`,
      ),
    );
  });

  it("prints the payment summary from the company's settings", async () => {
    settingsState.settings = makeCompanySettings({
      bankgiro: "5050-1055",
      accounting_method: "accrual",
    } as Partial<CompanySettings>);

    renderEditor(<InvoiceEditor mode="create" />);

    expect(
      await screen.findByText(sv.invoice_editor_form.payment_title),
    ).toBeTruthy();
    expect((await screen.findAllByText(/5050-1055/)).length).toBeGreaterThan(0);
  });

  it("shows the voucher the API proposes in the send confirm", async () => {
    settingsState.settings = makeCompanySettings({
      bankgiro: "5050-1055",
      accounting_method: "accrual",
    } as Partial<CompanySettings>);
    apiFetch.mockImplementation(async (path: string) => {
      if (path === "/invoices/count") return json({ data: { count: 3 } });
      if (path.startsWith("/invoices/next-number"))
        return json({ data: { preview: "1001" } });
      if (path.startsWith("/invoices/deduction-history"))
        return json({ data: [] });
      if (path === "/cash-accounts/payee-defaults")
        return json({ data: { accounts: [], defaults: [] } });
      if (path === "/invoices/editor/voucher-preview")
        return json({
          data: [
            {
              account_number: "1510",
              debit_amount: "1250",
              credit_amount: "0",
              line_description: "Kundfordran",
            },
            {
              account_number: "3001",
              debit_amount: "0",
              credit_amount: "1000",
              line_description: "Försäljning",
            },
            {
              account_number: "2611",
              debit_amount: "0",
              credit_amount: "250",
              line_description: "Utgående moms",
            },
          ],
          accrual_dates: ["2026-11-01", "2026-12-01"],
        });
      return json({ error: "not in this test" }, 500);
    });
    const copy: InvoiceCopyInitial = {
      source_invoice_number: "1000",
      customer_id: CUSTOMER.id,
      currency: "SEK",
      document_type: "invoice",
      our_reference: "",
      notes: "",
      ore_rounding: null,
      default_dimensions: {},
      payment_cash_account_id: null,
      domestic_reverse_charge: false,
      items: [
        {
          line_type: "product",
          description: "Konsulttimmar",
          quantity: 2,
          unit: "st",
          unit_price: 500,
          discount_percent: 0,
          vat_rate: 25,
          article_id: null,
          revenue_account: null,
          deduction_type: null,
          labor_hours: null,
          work_type: null,
          housing_designation: null,
          apartment_number: null,
          brf_org_number: null,
          accrual_period_start: null,
          accrual_period_end: null,
          accrual_balance_account: null,
          dimensions: null,
        },
      ],
    };

    renderEditor(<InvoiceEditor mode="copy" initial={copy} />);
    await screen.findByText(sv.invoice_editor_form.payment_title);
    const primary = screen
      .getAllByRole("button")
      .find((button) =>
        /^(Skicka|Skapa)/.test(button.textContent?.trim() ?? ""),
      );
    expect(primary).toBeTruthy();
    fireEvent.click(primary as HTMLElement);

    await waitFor(() =>
      expect(requested()).toContain("/invoices/editor/voucher-preview"),
    );
    const call = apiFetch.mock.calls.find(
      (c) => c[0] === "/invoices/editor/voucher-preview",
    );
    expect(JSON.parse(call?.[1].body)).toMatchObject({
      currency: "SEK",
      vatRegistered: true,
      items: [{ quantity: 2, unit_price: 500, vat_rate: 25 }],
    });
    expect((await screen.findAllByText("1510")).length).toBeGreaterThan(0);
    expect(screen.getAllByText("3001").length).toBeGreaterThan(0);
    expect(
      screen.getByText(/Dessutom bokförs 2 periodiseringar, den första/),
    ).toBeTruthy();
  });

  it("opens the kontantfaktura confirm on ?intent=issue_paid and issues nothing by itself", async () => {
    url.search = "intent=issue_paid";
    settingsState.settings = makeCompanySettings({
      bankgiro: "5050-1055",
      accounting_method: "cash",
    } as Partial<CompanySettings>);
    const answers = apiFetch.getMockImplementation();
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path.startsWith("/invoices/paid-at-issue-accounts"))
        return json({
          data: { provider_accounts: [], order_account: "1910" },
        });
      if (path === "/invoices/editor/cash-voucher-preview")
        return json({
          data: [
            { account_number: "1910", debit_amount: 1250, credit_amount: 0 },
            { account_number: "3001", debit_amount: 0, credit_amount: 1000 },
            { account_number: "2611", debit_amount: 0, credit_amount: 250 },
          ],
        });
      return answers?.(path, init);
    });
    const draft = {
      ...makeInvoice({
        status: "draft",
        invoice_number: null,
        customer_id: CUSTOMER.id,
        invoice_date: "2026-05-01",
        due_date: "2026-05-31",
      }),
      items: [
        {
          id: "33333333-3333-4333-8333-333333333333",
          sort_order: 0,
          line_type: "product",
          description: "Konsulttimmar",
          quantity: 2,
          unit: "st",
          unit_price: 500,
          line_total: 1000,
          vat_rate: 25,
          vat_amount: 250,
        },
      ],
    } as unknown as InvoiceForEdit;

    renderEditor(<InvoiceEditor mode="edit" initial={draft} />);

    expect(
      await screen.findByText(
        sv.invoice_editor_shell.action_issue_paid_confirm,
      ),
    ).toBeTruthy();
    expect(router.replace).toHaveBeenCalledWith("/invoices/new", {
      scroll: false,
    });
    expect(requested()).toContain(
      `/invoices/paid-at-issue-accounts?invoice_id=${draft.id}`,
    );
    await waitFor(() =>
      expect(requested()).toContain("/invoices/editor/cash-voucher-preview"),
    );
    const call = apiFetch.mock.calls.find(
      (c) => c[0] === "/invoices/editor/cash-voucher-preview",
    );
    // The order's account wins, and kontantmetoden defers the ROT/RUT share.
    expect(JSON.parse(call?.[1].body)).toMatchObject({
      invoiceDate: "2026-05-01",
      settlementAccountNumber: "1910",
      deferDeductionShare: true,
      items: [{ quantity: 2, unit_price: 500, vat_rate: 25 }],
    });
    expect((await screen.findAllByText("2611")).length).toBeGreaterThan(0);
    expect(
      apiFetch.mock.calls.filter(
        ([path, init]) =>
          init?.method !== undefined && !String(path).includes("preview"),
      ),
    ).toEqual([]);
  });
});
