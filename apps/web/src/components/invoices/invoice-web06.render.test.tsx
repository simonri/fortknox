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
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CreditNoteEditor } from "@/components/invoices/editor/CreditNoteEditor";
import SendInvoiceDialog from "@/components/invoices/SendInvoiceDialog";
import type { InvoiceWithRelations } from "@/components/invoices/types";
import UnitPicker from "@/components/invoices/UnitPicker";
import { VatTreatmentNotice } from "@/components/invoices/VatTreatmentNotice";
import { makeInvoice } from "@/lib/invoices/test-helpers";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import type { Customer } from "@/types";

/**
 * invoicing.web.06 (Accounted has no test of these four components): each mounts, reads what it read in Accounted
 * through the API paths minus /api, and writes the body Accounted's fetch sent. The send dialog's verifikat comes
 * from POST /invoices/send-proposal and the credit page's reversal from POST
 * /invoices/editor/credit-note-voucher-preview (DECISIONS invoicing.web.06).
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

vi.mock("@/lib/bookkeeping/bas-catalog-client", () => ({
  loadBasCatalog: async () => [],
}));

const SETTINGS = vi.hoisted(
  () =>
    ({
      entity_type: "aktiebolag",
      accounting_method: "accrual",
      email: "me@foretag.se",
      invoice_email_cc_addresses: null,
      invoice_email_bcc_addresses: null,
      bankgiro: "991-2346",
      company_name: "Testbolaget AB",
      org_number: "5560360793",
      address_line1: "Gatan 1",
      postal_code: "111 22",
      city: "Stockholm",
    }) as Record<string, unknown>,
);
const CASH_ACCOUNTS = vi.hoisted(() => [] as Record<string, unknown>[]);
const PERIODS = vi.hoisted(() => [
  {
    id: "p1",
    name: "2026",
    period_start: "2026-01-01",
    period_end: "2026-12-31",
  },
]);
const ACCOUNTS = vi.hoisted(() => [
  { account_number: "1510", account_name: "Kundfordringar" },
  { account_number: "3001", account_name: "Försäljning 25 %" },
  { account_number: "2611", account_name: "Utgående moms 25 %" },
]);
vi.mock("@/lib/reference-data/hooks", () => ({
  useCompanySettings: () => ({
    settings: SETTINGS,
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useFiscalPeriods: () => ({
    periods: PERIODS,
    isLoading: false,
    error: null,
  }),
  useAccounts: () => ({ accounts: ACCOUNTS, isLoading: false, error: null }),
  useCashAccounts: () => ({ cashAccounts: CASH_ACCOUNTS, isLoading: false }),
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
  apiFetch.mockReset();
  toastMock.mockReset();
  router.push.mockReset();
  router.replace.mockReset();
  apiFetch.mockImplementation(
    async (path: string, init?: { method?: string; body?: string }) => {
      const route = routes[path];
      return route ? route(init) : json({ error: "not in this test" }, 500);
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

const CUSTOMER = {
  id: "22222222-2222-4222-8222-222222222222",
  name: "Kund AB",
  customer_type: "swedish_business",
  country: "SE",
  email: "kund@example.se",
  language: "sv",
} as unknown as Customer;

const ITEM = {
  id: "item-1",
  invoice_id: "44444444-4444-4444-8444-444444444444",
  sort_order: 0,
  line_type: "product",
  description: "Konsulttid",
  quantity: 2,
  unit: "tim",
  unit_price: 500,
  line_total: 1000,
  vat_rate: 25,
  vat_amount: 250,
};

const DRAFT = {
  ...makeInvoice({
    id: "44444444-4444-4444-8444-444444444444",
    invoice_number: "F-7",
    invoice_date: "2026-10-01",
    status: "draft",
    total: 1250,
    subtotal: 1000,
    vat_amount: 250,
    currency: "SEK",
  }),
  customer: CUSTOMER,
  items: [ITEM],
} as unknown as InvoiceWithRelations;

const PROPOSED = [
  {
    account_number: "1510",
    debit_amount: "1250",
    credit_amount: "",
    line_description: "Faktura F-7",
  },
  {
    account_number: "3001",
    debit_amount: "",
    credit_amount: "1000",
    line_description: "Faktura F-7",
  },
  {
    account_number: "2611",
    debit_amount: "",
    credit_amount: "250",
    line_description: "Faktura F-7",
  },
];

describe("SendInvoiceDialog", () => {
  it("mark-sent: edits the rows POST /invoices/send-proposal proposed and posts no body when untouched", async () => {
    routes["/invoices/send-proposal"] = () => json({ data: PROPOSED });
    routes[`/invoices/${DRAFT.id}/mark-sent`] = () =>
      json({ success: true, status: "sent", journal_entry_id: "je-1" });
    const onSuccess = vi.fn();
    renderSv(
      <SendInvoiceDialog
        open
        onOpenChange={() => {}}
        invoice={DRAFT}
        mode="manual"
        onSuccess={onSuccess}
      />,
    );

    // The proposal reads as a table; "Ändra konteringen" turns it into the editor.
    fireEvent.click(
      await screen.findByRole("button", {
        name: sv.invoice_send_dialog.edit_lines,
      }),
    );
    expect(sentBody("/invoices/send-proposal")).toMatchObject({
      entityType: "aktiebolag",
      invoice: { id: DRAFT.id, invoice_number: "F-7", total: 1250 },
    });
    expect(await screen.findAllByDisplayValue("1250,00")).toHaveLength(1);
    expect(screen.getAllByDisplayValue("250,00")).toHaveLength(1);

    const confirm = screen.getByRole("button", {
      name: sv.invoice_send_dialog.mark_as_sent_and_book,
    });
    await waitFor(() =>
      expect((confirm as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(onSuccess).toHaveBeenCalledWith({ partial: false }),
    );
    const [sent] = calls(`/invoices/${DRAFT.id}/mark-sent`);
    expect(sent.method).toBe("POST");
    expect(sent.body).toBeUndefined();
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        title: sv.invoice_send_dialog.mark_book_success_title,
      }),
    );
  });

  it("email: null fixed copies mean none, and the extra copies behind Fler alternativ are sent", async () => {
    routes["/invoices/send-proposal"] = () => json({ data: PROPOSED });
    routes[`/invoices/${DRAFT.id}/send`] = () =>
      json({ success: true, message: "Skickad" });
    renderSv(
      <SendInvoiceDialog
        open
        onOpenChange={() => {}}
        invoice={DRAFT}
        mode="email"
        onSuccess={() => {}}
      />,
    );

    // Fast CC and Fast BCC: the company's own address is no longer a silent copy.
    expect(
      await screen.findAllByText(sv.invoice_send_dialog.recipient_none),
    ).toHaveLength(2);
    expect(screen.queryByText("me@foretag.se")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: sv.common.more_options }),
    );
    fireEvent.change(
      screen.getByLabelText(
        sv.invoice_send_dialog.recipient_additional_cc_label,
      ),
      { target: { value: "ekonomi@kund.se" } },
    );
    const confirm = screen.getByRole("button", {
      name: sv.invoice_send_dialog.send_invoice_and_book,
    });
    await waitFor(() =>
      expect((confirm as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(calls(`/invoices/${DRAFT.id}/send`)).toHaveLength(1),
    );
    expect(sentBody(`/invoices/${DRAFT.id}/send`)).toEqual({
      additional_cc: ["ekonomi@kund.se"],
    });
  });

  it("a credit note whose original is not found (404) books at issue, as maybeSingle's null row did", async () => {
    const credit = {
      ...DRAFT,
      id: "55555555-5555-4555-8555-555555555555",
      invoice_number: "KR-F-7",
      credited_invoice_id: "66666666-6666-4666-8666-666666666666",
    } as InvoiceWithRelations;
    routes[`/invoices/${credit.credited_invoice_id}`] = () =>
      json({ error: { code: "INVOICE_NOT_FOUND" } }, 404);
    routes["/invoices/send-proposal"] = () => json({ data: PROPOSED });
    renderSv(
      <SendInvoiceDialog
        open
        onOpenChange={() => {}}
        invoice={credit}
        mode="manual"
        onSuccess={() => {}}
      />,
    );

    // A credit note's rows are shown, never edited.
    await screen.findByText("1510");
    expect(
      screen.queryByRole("button", { name: sv.invoice_send_dialog.edit_lines }),
    ).toBeNull();
    expect(
      screen.getByRole("button", {
        name: sv.invoice_send_dialog.mark_credit_note_sent_and_book,
      }),
    ).toBeTruthy();
  });

  it("a failed original read is said in the dialog, and Försök igen loads it", async () => {
    const credit = {
      ...DRAFT,
      credited_invoice_id: "66666666-6666-4666-8666-666666666666",
    } as InvoiceWithRelations;
    let reads = 0;
    routes[`/invoices/${credit.credited_invoice_id}`] = () =>
      reads++ === 0
        ? json({ error: "boom" }, 500)
        : json({ data: { journal_entry_id: "je-1", status: "sent" } });
    routes["/invoices/send-proposal"] = () => json({ data: PROPOSED });
    const onOpenChange = vi.fn();
    renderSv(
      <SendInvoiceDialog
        open
        onOpenChange={onOpenChange}
        invoice={credit}
        mode="manual"
        onSuccess={() => {}}
      />,
    );
    await screen.findByText(sv.invoice_send_dialog.original_invoice_failed);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(toastMock).not.toHaveBeenCalled();
    expect(calls("/invoices/send-proposal")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    await screen.findByText("1510");
  });

  it("a refused send is said in the footer and keeps the dialog open", async () => {
    routes["/invoices/send-proposal"] = () => json({ data: PROPOSED });
    routes[`/invoices/${DRAFT.id}/mark-sent`] = () =>
      json({ error: { code: "INVOICE_NOT_FOUND" } }, 404);
    const onOpenChange = vi.fn();
    renderSv(
      <SendInvoiceDialog
        open
        onOpenChange={onOpenChange}
        invoice={DRAFT}
        mode="manual"
        onSuccess={() => {}}
      />,
    );
    const confirm = screen.getByRole("button", {
      name: sv.invoice_send_dialog.mark_as_sent_and_book,
    });
    await waitFor(() =>
      expect((confirm as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.click(confirm);
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain(
      sv.invoice_send_dialog.send_failed_title,
    );
    expect(toastMock).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it("an offert is sent as an offert and never shows a verifikat (crm#1202)", async () => {
    const quote = {
      ...DRAFT,
      document_type: "quote",
    } as InvoiceWithRelations;
    renderSv(
      <SendInvoiceDialog
        open
        onOpenChange={() => {}}
        invoice={quote}
        mode="email"
        onSuccess={() => {}}
      />,
    );
    await screen.findByText(/En offert bokförs inte/);
    expect(
      screen.getByRole("button", { name: sv.invoice_send_dialog.send_quote }),
    ).toBeTruthy();
    expect(calls("/invoices/send-proposal")).toHaveLength(0);
  });

  it("a kontantmetod ROT credit note proposes with the share its original's payout booked", async () => {
    const original = "66666666-6666-4666-8666-666666666666";
    const credit = {
      ...DRAFT,
      credited_invoice_id: original,
      items: [{ ...ITEM, deduction_type: "rot" }],
    } as unknown as InvoiceWithRelations;
    routes[`/invoices/${original}`] = () =>
      json({ data: { id: original, status: "paid", paid_amount: 875 } });
    routes[
      `/invoices/${original}/deduction-share-booked?credit_date=2026-10-01`
    ] = () => json({ data: { booked_sek: 0 } });
    routes["/invoices/send-proposal"] = () => json({ data: PROPOSED });
    SETTINGS.accounting_method = "cash";
    try {
      renderSv(
        <SendInvoiceDialog
          open
          onOpenChange={() => {}}
          invoice={credit}
          mode="manual"
          onSuccess={() => {}}
        />,
      );
      await screen.findByText("1510");
      expect(sentBody("/invoices/send-proposal").deductionBookedSek).toBe(0);
    } finally {
      SETTINGS.accounting_method = "accrual";
    }
  });

  it("a currency with no account holds the send until one is chosen for it", async () => {
    CASH_ACCOUNTS.push({
      id: "ca-1",
      ledger_account: "1930",
      name: "Företagskonto",
      currency: "SEK",
      enabled: true,
      iban: "SE4550000000058398257466",
      bic: "ESSESESS",
      bank_connection: null,
    });
    routes["/invoices/send-proposal"] = () => json({ data: PROPOSED });
    routes["/cash-accounts/ca-1"] = () => json({ data: {} });
    routes["/cash-accounts/payee-defaults"] = () => json({ data: {} });
    try {
      renderSv(
        <SendInvoiceDialog
          open
          onOpenChange={() => {}}
          invoice={
            {
              ...DRAFT,
              currency: "EUR",
              exchange_rate: 11,
              total_sek: 13750,
            } as InvoiceWithRelations
          }
          mode="manual"
          onSuccess={() => {}}
        />,
      );
      fireEvent.click(
        await screen.findByRole("button", { name: /Företagskonto/ }),
      );
      await waitFor(() =>
        expect(sentBody("/cash-accounts/payee-defaults")).toEqual({
          currency: "EUR",
          cash_account_id: "ca-1",
        }),
      );
      expect(
        (
          screen.getByRole("button", {
            name: sv.invoice_send_dialog.mark_as_sent_and_book,
          }) as HTMLButtonElement
        ).disabled,
      ).toBe(true);
    } finally {
      CASH_ACCOUNTS.length = 0;
    }
  });
});

describe("VatTreatmentNotice", () => {
  const EU_CUSTOMER = {
    id: "77777777-7777-4777-8777-777777777777",
    customer_type: "eu_business",
    country: "DE",
    vat_number: "DE123456789",
    vat_number_validated: false,
  } as const;

  it("renders nothing for a Swedish business at 25 %", () => {
    const { container } = renderSv(
      <VatTreatmentNotice customer={CUSTOMER} lineVatRates={[25]} />,
    );
    expect(container.textContent).toBe("");
  });

  it("validates the VAT number through POST /vat/validate and reports it", async () => {
    routes["/vat/validate"] = () =>
      json({ valid: true, name: "Kunde GmbH", vat_number: "DE123456789" });
    const onValidated = vi.fn();
    renderSv(
      <VatTreatmentNotice
        customer={EU_CUSTOMER}
        lineVatRates={[0]}
        onValidated={onValidated}
      />,
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.vat_treatment_notice.validate_action,
      }),
    );
    await waitFor(() =>
      expect(onValidated).toHaveBeenCalledWith({
        vat_number: "DE123456789",
        name: "Kunde GmbH",
      }),
    );
    expect(sentBody("/vat/validate")).toEqual({
      vat_number: "DE123456789",
      customer_id: EU_CUSTOMER.id,
    });
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        title: sv.vat_treatment_notice.validated_title,
      }),
    );
  });
});

describe("UnitPicker", () => {
  it("shows the current unit, lists the suggestions and commits a typed unit with Enter", async () => {
    const onChange = vi.fn();
    renderSv(<UnitPicker value="st" onChange={onChange} aria-label="Enhet" />);
    const trigger = screen.getByRole("button", { name: "Enhet: st" });
    fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false });
    const custom = await screen.findByLabelText(sv.unit_picker.custom_label);
    expect(screen.getAllByRole("menuitemradio").length).toBeGreaterThan(1);
    fireEvent.change(custom, { target: { value: "  EUR  " } });
    fireEvent.keyDown(custom, { key: "Enter" });
    expect(onChange).toHaveBeenCalledWith("EUR");
  });
});

describe("CreditNoteEditor", () => {
  const ISSUED = {
    ...DRAFT,
    status: "sent",
    journal_entry_id: "je-1",
  } as InvoiceWithRelations;

  it("loads the original through GET /invoices/{id} and states the reversal the API proposes", async () => {
    routes[`/invoices/${ISSUED.id}`] = () => json({ data: ISSUED });
    routes["/invoices/editor/credit-note-voucher-preview"] = () =>
      json({
        data: [
          {
            account_number: "1510",
            debit_amount: "",
            credit_amount: "1250",
            line_description: "Kreditfaktura KR-F-7",
          },
          {
            account_number: "3001",
            debit_amount: "1000",
            credit_amount: "",
            line_description: "Kreditfaktura KR-F-7",
          },
          {
            account_number: "2611",
            debit_amount: "250",
            credit_amount: "",
            line_description: "Kreditfaktura KR-F-7",
          },
        ],
      });
    renderSv(<CreditNoteEditor invoiceId={ISSUED.id} />);

    await screen.findByText("Konsulttid");
    expect(
      screen.getAllByText(sv.invoice_credit.meta.replace("{number}", "KR-F-7"))
        .length,
    ).toBeGreaterThan(0);
    expect(calls("/invoices/editor/credit-note-voucher-preview")).toHaveLength(
      0,
    );

    fireEvent.keyDown(window, { key: "Enter", ctrlKey: true });
    await screen.findByText("Kundfordringar");
    const body = sentBody("/invoices/editor/credit-note-voucher-preview");
    expect(body).toMatchObject({
      entityType: "aktiebolag",
      original: { id: ISSUED.id, invoice_number: "F-7" },
    });
    expect(typeof body.today).toBe("string");
  });

  it("sends a non-issued invoice back to its page", async () => {
    routes[`/invoices/${DRAFT.id}`] = () => json({ data: DRAFT });
    renderSv(<CreditNoteEditor invoiceId={DRAFT.id} />);
    await waitFor(() =>
      expect(router.push).toHaveBeenCalledWith(`/invoices/${DRAFT.id}`),
    );
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        title: sv.invoice_credit.cannot_credit_title,
      }),
    );
  });
});
