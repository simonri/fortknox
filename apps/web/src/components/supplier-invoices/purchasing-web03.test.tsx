// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import TransactionMatchPicker from "@/components/inbox/TransactionMatchPicker";
import NewSupplierInvoiceDialog from "@/components/supplier-invoices/NewSupplierInvoiceDialog";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import type { InvoiceExtractionResult } from "@/types";

/**
 * purchasing.web.03 and purchasing.delta.04 (Accounted has no test for these components): the supplier-invoice dialog
 * with the underlag beside its editor, and the invoice inbox's transaction match picker, mounted against the API reads
 * that replaced their fetch('/api/...') calls.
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
// One object, as the hook's memoised reads: the editor's effects run on a new suppliers array.
const REFERENCE_DATA = vi.hoisted(() => ({
  suppliers: [SUPPLIER],
  refreshSuppliers: () => undefined,
  suppliersLoaded: true,
  accounts: [],
  entityType: "aktiebolag",
  accountingMethod: "accrual",
  bookingMoment: "issue",
  oreRoundingChoice: null,
  setOreRounding: () => undefined,
  dimensionsEnabled: false,
  vatRegistered: true,
  periods: [],
  periodsLoaded: false,
}));
vi.mock("@/components/supplier-invoices/use-supplier-invoice-data", () => ({
  useSupplierInvoiceData: () => REFERENCE_DATA,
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
  vi.unstubAllGlobals();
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
    // No supplier yet: the always-enabled primary focuses the supplier field instead of posting.
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getByPlaceholderText("Sök leverantör"),
      ),
    );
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
          body: {
            data: {
              exists: true,
              existing: {
                id: "si-9",
                supplier_invoice_number: "4711",
                arrival_number: 9,
                invoice_date: "2026-02-01",
                total: 1250,
                currency: "SEK",
                ore_rounding: false,
                status: "paid",
                voucher: { journal_entry_id: "je-1", label: "A71" },
                payment: { state: "paid", paid_at: "2026-02-20" },
              },
              reference: null,
            },
          },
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
    expect(
      await screen.findByText(/används redan på verifikat A71/),
    ).toBeTruthy();
    expect(
      screen
        .getByText(sv.supplier_invoice_editor.duplicate_warning_link)
        .getAttribute("href"),
    ).toBe("/supplier-invoices/si-9");
  });

  it("books the reading's row on prefillAccount and settles against the matched bank row in one request", async () => {
    serve((path) => {
      if (path === "/extensions/ext/invoice-inbox/items/item-1")
        return {
          status: 200,
          body: {
            data: {
              id: "item-1",
              extracted_data: extraction({
                lineItems: [
                  {
                    description: "Virke",
                    quantity: 1,
                    unitPrice: 1000,
                    lineTotal: 1000,
                    vatRate: 25,
                    accountSuggestion: null,
                  },
                ],
                totals: { subtotal: 1000, vatAmount: 250, total: 1250 },
              } as Partial<InvoiceExtractionResult>),
              matched_supplier_id: "sup-1",
              document_id: "doc-1",
            },
          },
        };
      if (path === "/inkorg/items/item-1/register-and-settle")
        return {
          status: 200,
          body: {
            data: {
              supplier_invoice_id: "si-10",
              arrival_number: 10,
              settled: true,
              settlement_error: null,
            },
          },
        };
      return undefined;
    });
    const onCreated = vi.fn();
    mount(
      <NewSupplierInvoiceDialog
        open
        inboxItemId="item-1"
        prefillAccount="4010"
        settleWith={{
          transactionId: "tx-1",
          date: "2026-03-05",
          amount: -1250,
          currency: "SEK",
          counterparty: "DEROME",
        }}
        onOpenChange={vi.fn()}
        onCreated={onCreated}
      />,
    );
    expect(await screen.findByDisplayValue("4711")).toBeTruthy();
    expect(
      screen.getByText(/Betalningen kopplas till bankraden .*DEROME/),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.supplier_invoice_editor.register_and_mark_paid,
      }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: sv.supplier_invoice_editor.review_dialog_confirm,
      }),
    );
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith("si-10"));
    const post = calls().find(
      ([path]) => path === "/inkorg/items/item-1/register-and-settle",
    );
    const body = JSON.parse(String(post?.[1]?.body));
    expect(body.transaction_id).toBe("tx-1");
    expect(body.invoice.supplier_invoice_number).toBe("4711");
    expect(body.invoice.items).toEqual([
      expect.objectContaining({
        description: "Virke",
        amount: 1000,
        account_number: "4010",
        vat_rate: 0.25,
      }),
    ]);
    expect(
      calls().some(
        ([path, init]) =>
          path === "/supplier-invoices" && init?.method === "POST",
      ),
    ).toBe(false);
  });

  const WITH_DOCUMENT = (mime: string) =>
    serve((path) =>
      path === "/documents/doc-1"
        ? { status: 200, body: { data: { mime_type: mime } } }
        : undefined,
    );
  const dialog = (
    props: Partial<Parameters<typeof NewSupplierInvoiceDialog>[0]> = {},
  ) => (
    <NewSupplierInvoiceDialog
      open
      onOpenChange={vi.fn()}
      onCreated={vi.fn()}
      {...props}
    />
  );

  it("shows the form alone, without the view switch, when there is no underlag", async () => {
    serve(() => undefined);
    mount(dialog());
    await screen.findByText(sv.supplier_invoice_editor.page_title);
    expect(
      screen.queryByLabelText(sv.supplier_invoice_editor.underlag_view_label),
    ).toBe(null);
    expect(calls().some(([p]) => p.startsWith("/documents/"))).toBe(false);
  });

  it("reads the underlag beside the form and switches between the two", async () => {
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: () => "blob:x",
        revokeObjectURL: () => {},
      }),
    );
    WITH_DOCUMENT("application/pdf");
    mount(dialog({ inboxItemId: "item-1", documentId: "doc-1" }));
    await waitFor(() =>
      expect(calls().map(([p]) => p)).toContain("/documents/doc-1/inline"),
    );
    const pane = () =>
      screen
        .getByRole("button", { name: sv.common.open_in_new_tab })
        .closest(".mx-5") as HTMLElement;
    expect(pane().className).toMatch(/(^| )hidden( |$)/);
    fireEvent.click(
      within(
        screen.getByLabelText(sv.supplier_invoice_editor.underlag_view_label),
      ).getByText(sv.supplier_invoice_editor.underlag_view_document),
    );
    expect(pane().className).not.toMatch(/(^| )hidden( |$)/);
    // The form stays mounted behind the document.
    expect(
      screen.getByText(sv.supplier_invoice_editor.next_step_supplier),
    ).toBeTruthy();
  });

  it("offers the file of a type no viewer draws instead of a preview", async () => {
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: () => "blob:x",
        revokeObjectURL: () => {},
      }),
    );
    WITH_DOCUMENT("application/msword");
    mount(dialog({ inboxItemId: "item-1", documentId: "doc-1" }));
    expect(
      await screen.findByText(
        sv.supplier_invoice_editor.underlag_preview_unsupported,
      ),
    ).toBeTruthy();
    const tab = {
      closed: false,
      close: vi.fn(),
      location: { href: "" },
      document: { write: vi.fn(), title: "", body: { textContent: "" } },
    };
    vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    fireEvent.click(
      screen.getByRole("button", { name: sv.common.open_in_new_tab }),
    );
    await waitFor(() =>
      expect(calls().map(([p]) => p)).toContain(
        "/documents/doc-1/inline?original=1",
      ),
    );
  });

  it("closes on Escape while untouched, and holds it once something was changed", async () => {
    serve(() => undefined);
    const onOpenChange = vi.fn();
    mount(dialog({ onOpenChange }));
    const title = await screen.findByText(
      sv.supplier_invoice_editor.page_title,
    );
    const register = screen.getByRole("button", {
      name: sv.supplier_invoice_editor.review_and_register,
    });
    fireEvent.pointerDown(register);
    fireEvent.keyDown(title, { key: "Escape" });
    expect(onOpenChange).not.toHaveBeenCalled();
    cleanup();
    mount(dialog({ onOpenChange }));
    fireEvent.keyDown(
      await screen.findByText(sv.supplier_invoice_editor.page_title),
      { key: "Escape" },
    );
    expect(onOpenChange).toHaveBeenCalledWith(false);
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

  it("ranks the unbooked bank rows best match first", async () => {
    serve((path) =>
      path === "/transactions?unmatched=true"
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
      if (path.startsWith("/transactions?unmatched=true"))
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
        "/transactions?unmatched=true&q=Acme",
      ),
    );
    fireEvent.click(await screen.findByText("Acme faktura"));
    await waitFor(() => expect(onMatched).toHaveBeenCalledWith("tx-1"));
    expect(onClose).toHaveBeenCalled();
    const post = calls().find(([, init]) => init?.method === "POST");
    expect(post?.[1]?.body).toBe(JSON.stringify({ transaction_id: "tx-1" }));
  });
  it("says a failed load in place of the rows and loads again on retry", async () => {
    let fail = true;
    serve((path) => {
      if (path !== "/transactions?unmatched=true") return undefined;
      return fail
        ? { status: 500, body: { error: "boom" } }
        : { status: 200, body: { data: [TX("tx-1")] } };
    });
    mount(picker());
    expect(
      await screen.findByText("Kunde inte hämta transaktioner"),
    ).toBeTruthy();
    fail = false;
    fireEvent.click(screen.getByRole("button", { name: "Försök igen" }));
    expect(await screen.findByText("Kortköp")).toBeTruthy();
  });

  it("offers to clear a search that finds nothing", async () => {
    serve((path) =>
      path === "/transactions?unmatched=true"
        ? { status: 200, body: { data: [TX("tx-1")] } }
        : undefined,
    );
    mount(picker());
    await screen.findByText("Kortköp");
    fireEvent.change(screen.getByPlaceholderText("Sök i alla transaktioner…"), {
      target: { value: "Zzz" },
    });
    expect(
      await screen.findByText(
        'Inga okategoriserade transaktioner matchar "Zzz".',
      ),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: sv.common.clear_search }),
    );
    expect(await screen.findByText("Kortköp")).toBeTruthy();
  });

  it("keeps the picker open with the reason when the match is refused", async () => {
    const onMatched = vi.fn();
    const onClose = vi.fn();
    serve((path, init) => {
      if (init?.method === "POST")
        return { status: 409, body: { error: "Redan matchad" } };
      return path === "/transactions?unmatched=true"
        ? { status: 200, body: { data: [TX("tx-1")] } }
        : undefined;
    });
    mount(picker(onMatched, onClose));
    fireEvent.click(await screen.findByText("Kortköp"));
    await waitFor(() =>
      expect(calls().some(([, init]) => init?.method === "POST")).toBe(true),
    );
    await waitFor(() =>
      expect(
        (screen.getByText("Kortköp").closest("button") as HTMLButtonElement)
          .disabled,
      ).toBe(false),
    );
    expect(onMatched).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });
});
