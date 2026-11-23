// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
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
import { afterEach, describe, expect, it, vi } from "vitest";
import TransactionMatchPicker from "@/components/inbox/TransactionMatchPicker";
import { PurchasesFlow } from "@/components/purchases/PurchasesFlow";
import NewSupplierInvoiceDialog from "@/components/supplier-invoices/NewSupplierInvoiceDialog";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import type { InvoiceExtractionResult } from "@/types";

/**
 * purchasing.web.03 (Accounted has no test for these components): the supplier-invoice dialog and its editor, the
 * invoice inbox's transaction match picker and the purchases flow, mounted against the API reads that replaced their
 * fetch('/api/...') and supabase-js calls.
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
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
}));

const SUPPLIER = vi.hoisted(() => ({
  id: "sup-1",
  name: "Derome AB",
  org_number: "556000-0001",
  supplier_type: "swedish_business",
  default_expense_account: null,
  default_payment_terms: 30,
  default_currency: "SEK",
  bankgiro: null,
  plusgiro: null,
}));
vi.mock("@/components/supplier-invoices/use-supplier-invoice-data", () => ({
  useSupplierInvoiceData: () => ({
    suppliers: [SUPPLIER],
    refreshSuppliers: vi.fn(),
    suppliersLoaded: true,
    accounts: [],
    entityType: "aktiebolag",
    accountingMethod: "accrual",
    bookingMoment: "issue",
    oreRounding: false,
    setOreRounding: vi.fn(),
    dimensionsEnabled: false,
    vatRegistered: true,
    periods: [],
    periodsLoaded: false,
  }),
}));

type Route = (
  path: string,
  init?: { method?: string; body?: unknown },
) => { status: number; body: unknown } | undefined;

function serve(route: Route) {
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string; body?: unknown }) => {
      const answer = route(path, init) ?? { status: 200, body: { data: [] } };
      return new Response(JSON.stringify(answer.body), {
        status: answer.status,
      });
    },
  );
}

function calls(): Array<[string, { method?: string; body?: unknown }?]> {
  return apiFetch.mock.calls as Array<
    [string, { method?: string; body?: unknown }?]
  >;
}

function mount(node: ReactNode) {
  render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider
        locale="sv"
        messages={sv}
        onError={() => {}}
        timeZone="Europe/Stockholm"
      >
        <TooltipProvider>{node}</TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  vi.restoreAllMocks();
});

function extraction(
  overrides: Partial<InvoiceExtractionResult> = {},
): InvoiceExtractionResult {
  return {
    supplier: {
      name: "Derome AB",
      orgNumber: null,
      vatNumber: null,
      address: null,
      bankgiro: null,
      plusgiro: null,
    },
    invoice: {
      invoiceNumber: "4711",
      invoiceDate: "2026-03-01",
      dueDate: "2026-03-31",
      paymentReference: null,
      currency: "SEK",
    },
    lineItems: [],
    totals: { subtotal: null, vatAmount: null, total: 1250 },
    ...overrides,
  } as InvoiceExtractionResult;
}

describe("NewSupplierInvoiceDialog", () => {
  it("renders nothing while closed", () => {
    mount(
      <NewSupplierInvoiceDialog
        open={false}
        onOpenChange={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    expect(screen.queryByText(sv.supplier_invoice_editor.page_title)).toBe(
      null,
    );
  });

  it("opens the editor on the supplier step, which the primary routes focus to", async () => {
    serve(() => undefined);
    mount(
      <NewSupplierInvoiceDialog
        open
        onOpenChange={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    expect(
      await screen.findByText(sv.supplier_invoice_editor.page_title),
    ).toBeTruthy();
    expect(
      screen.getByText(sv.supplier_invoice_editor.next_step_supplier),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.supplier_invoice_editor.review_and_register,
      }),
    );
    // No supplier yet: the always-enabled primary opens the supplier menu instead of posting.
    expect(
      await screen.findByRole("menuitem", { name: /Derome AB/ }),
    ).toBeTruthy();
    expect(calls().some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("prefills an inbox item's extraction and checks its number against GET /supplier-invoices/exists", async () => {
    serve((path) => {
      if (path === "/extensions/ext/invoice-inbox/items/item-1")
        return {
          status: 200,
          body: {
            data: {
              id: "item-1",
              extracted_data: extraction(),
              matched_supplier_id: "sup-1",
              document_id: "doc-1",
            },
          },
        };
      if (path.startsWith("/supplier-invoices/exists"))
        return {
          status: 200,
          body: { data: { exists: true, existing: { id: "si-9" } } },
        };
      return undefined;
    });
    mount(
      <NewSupplierInvoiceDialog
        open
        inboxItemId="item-1"
        onOpenChange={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    expect(await screen.findByDisplayValue("4711")).toBeTruthy();
    expect(screen.getByText("Derome AB")).toBeTruthy();
    expect(
      screen.getByText(sv.supplier_invoice_editor.next_step_add_row),
    ).toBeTruthy();
    await waitFor(
      () =>
        expect(calls().map(([p]) => p)).toContain(
          "/supplier-invoices/exists?supplier_id=sup-1&number=4711",
        ),
      { timeout: 2000 },
    );
  });
});

const TX = (id: string, overrides: Record<string, unknown> = {}) => ({
  id,
  date: "2026-03-01",
  description: "Kortköp",
  merchant_name: null,
  amount: -100,
  currency: "SEK",
  amount_sek: null,
  exchange_rate: null,
  ...overrides,
});

describe("TransactionMatchPicker", () => {
  const picker = (onMatched = vi.fn(), onClose = vi.fn()) => (
    <TransactionMatchPicker
      open
      onClose={onClose}
      inboxItemId="item-1"
      extractedData={extraction({
        totals: { subtotal: null, vatAmount: null, total: 1250 },
      } as Partial<InvoiceExtractionResult>)}
      onMatched={onMatched}
    />
  );

  it("ranks the uncategorised candidates best match first", async () => {
    serve((path) =>
      path === "/extensions/ext/invoice-inbox/transaction-candidates"
        ? {
            status: 200,
            body: {
              data: [
                TX("tx-weak", { description: "Telia", amount: -99 }),
                TX("tx-strong", {
                  merchant_name: "Derome AB",
                  amount: -1250,
                }),
              ],
            },
          }
        : undefined,
    );
    mount(picker());
    const telia = await screen.findByText("Telia");
    const derome = screen.getAllByText("Derome AB").at(-1) as HTMLElement;
    expect(
      derome.compareDocumentPosition(telia) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.getByText("Stark match")).toBeTruthy();
  });

  it("searches the server from two characters and matches the picked row", async () => {
    const onMatched = vi.fn();
    const onClose = vi.fn();
    serve((path, init) => {
      if (
        path.startsWith("/extensions/ext/invoice-inbox/transaction-candidates")
      )
        return {
          status: 200,
          body: { data: [TX("tx-1", { description: "Acme faktura" })] },
        };
      if (
        path ===
          "/extensions/ext/invoice-inbox/items/item-1/match-transaction" &&
        init?.method === "POST"
      )
        return { status: 200, body: { data: { id: "item-1" } } };
      return undefined;
    });
    mount(picker(onMatched, onClose));
    fireEvent.change(
      await screen.findByPlaceholderText("Sök i alla transaktioner…"),
      { target: { value: "Acme" } },
    );
    await waitFor(() =>
      expect(calls().map(([p]) => p)).toContain(
        "/extensions/ext/invoice-inbox/transaction-candidates?search=Acme",
      ),
    );
    fireEvent.click(await screen.findByText("Acme faktura"));
    await waitFor(() => expect(onMatched).toHaveBeenCalledWith("tx-1"));
    expect(onClose).toHaveBeenCalled();
    const post = calls().find(([, init]) => init?.method === "POST");
    expect(post?.[1]?.body).toBe(JSON.stringify({ transaction_id: "tx-1" }));
  });
});

describe("PurchasesFlow", () => {
  it("counts the receipt funnel and the invoice stages", async () => {
    serve((path) => {
      if (path === "/extensions/ext/invoice-inbox/items?limit=500")
        return {
          status: 200,
          body: {
            data: {
              items: [
                {
                  status: "processing",
                  matched_transaction_id: null,
                  created_journal_entry_id: null,
                  created_supplier_invoice_id: null,
                },
                {
                  status: "received",
                  matched_transaction_id: "tx-1",
                  created_journal_entry_id: null,
                  created_supplier_invoice_id: null,
                },
                {
                  status: "received",
                  matched_transaction_id: null,
                  created_journal_entry_id: null,
                  created_supplier_invoice_id: "si-1",
                },
              ],
            },
          },
        };
      if (path === "/extensions/ext/invoice-inbox/purchases")
        return { status: 200, body: { data: { purchases: [{}, {}, {}, {}] } } };
      if (path === "/supplier-invoices/lifecycle")
        return { status: 200, body: { data: { counts: { approved: 7 } } } };
      return undefined;
    });
    mount(<PurchasesFlow />);
    const cell = async (label: string) =>
      (await screen.findByText(label)).closest("a")?.textContent ?? "";
    // missing 4, incoming 3, read 2, linked 2, booked 1.
    expect(await cell(sv.purchases_flow.r_missing)).toContain("4");
    expect(await cell(sv.purchases_flow.r_incoming)).toContain("3");
    expect(await cell(sv.purchases_flow.r_read)).toContain("2");
    expect(await cell(sv.purchases_flow.r_linked)).toContain("2");
    expect(await cell(sv.purchases_flow.r_booked)).toContain("1");
    expect(await cell(sv.supplier_invoices.stage_approved)).toContain("7");
  });

  it("offers a retry when a read fails", async () => {
    serve((path) =>
      path === "/supplier-invoices/lifecycle"
        ? { status: 500, body: { error: "boom" } }
        : undefined,
    );
    mount(<PurchasesFlow />);
    expect(await screen.findByText(sv.purchases_flow.load_failed)).toBeTruthy();
    const before = calls().length;
    fireEvent.click(screen.getByText(sv.purchases_flow.retry));
    await waitFor(() => expect(calls().length).toBeGreaterThan(before));
  });
});
