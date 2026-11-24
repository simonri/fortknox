// @vitest-environment jsdom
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
import { InvoiceReviewContent } from "@/components/invoices/InvoiceReviewContent";
import LinkVoucherPicker from "@/components/invoices/LinkVoucherPicker";
import NewRecurringScheduleDialog from "@/components/invoices/NewRecurringScheduleDialog";
import PaymentBookingDialog from "@/components/invoices/PaymentBookingDialog";
import RotRutLinkVoucherDialog from "@/components/invoices/RotRutLinkVoucherDialog";
import RotRutPayoutDialog from "@/components/invoices/RotRutPayoutDialog";
import type { InvoiceWithRelations } from "@/components/invoices/types";
import { getErrorEntry } from "@/lib/errors/structured-errors";
import { makeInvoice } from "@/lib/invoices/test-helpers";
import sv from "@/messages/sv.json";
import type { Customer, RecurringInvoiceSchedule } from "@/types";

/**
 * invoicing.web.05 (Accounted has no test of these six components): each mounts open, reads what it read in Accounted
 * through the API paths minus /api, and writes the body Accounted's fetch sent. The mark-paid dialog's proposed rows
 * come from POST /invoices/payment-proposal (DECISIONS invoicing.web.05), and its INVOICE_FX_RATE_MISSING answer
 * toasts the registry's Swedish sentence, as the TS's InvoiceFxRateMissingError did.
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

vi.mock("@/lib/browser/download-file", () => ({
  downloadFile: vi.fn(async () => ({ ok: true, filename: "f.xml" })),
  saveBlobToDisk: vi.fn(),
}));

const CUSTOMER = vi.hoisted(
  () =>
    ({
      id: "22222222-2222-4222-8222-222222222222",
      company_id: "11111111-1111-4111-8111-111111111111",
      name: "Kund AB",
      customer_type: "swedish_business",
      country: "SE",
      email: "kund@example.se",
      default_payment_terms: 30,
    }) as unknown as Customer,
);

// The reference lists keep their identity between renders, as the query cache's data does.
const CUSTOMERS = vi.hoisted(() => [] as Customer[]);
vi.mock("@/lib/reference-data/hooks", () => ({
  useCustomers: () => ({ customers: CUSTOMERS, isLoading: false, error: null }),
  useCompanySettings: () => ({
    settings: {
      entity_type: "aktiebolag",
      accounting_method: "accrual",
      ore_rounding: true,
      dimensions_enabled: false,
    },
    isLoading: false,
    error: null,
  }),
  useAccounts: () => ({ accounts: [], isLoading: false, error: null }),
  useCashAccounts: () => ({ cashAccounts: [], isLoading: false }),
  useDimensions: () => ({ dimensions: [] }),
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
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {node}
    </IntlProvider>,
  );
}

beforeEach(() => {
  CUSTOMERS.splice(0, CUSTOMERS.length, CUSTOMER);
  routes = {};
  apiFetch.mockReset();
  toastMock.mockReset();
  router.push.mockReset();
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
});

afterEach(cleanup);

const INVOICE = {
  ...makeInvoice({
    id: "44444444-4444-4444-8444-444444444444",
    invoice_number: "F-7",
    status: "sent",
    total: 1250,
    subtotal: 1000,
    vat_amount: 250,
    currency: "SEK",
  }),
  customer: CUSTOMER,
  items: [],
} as unknown as InvoiceWithRelations;

const PROPOSED = [
  {
    account_number: "1930",
    debit_amount: "1250",
    credit_amount: "",
    line_description: "Betalning faktura F-7",
  },
  {
    account_number: "1510",
    debit_amount: "",
    credit_amount: "1250",
    line_description: "Betalning faktura F-7",
  },
];

describe("PaymentBookingDialog", () => {
  it("pre-fills the rows POST /invoices/payment-proposal proposes and books them through mark-paid", async () => {
    routes["/invoices/payment-proposal"] = () => json({ data: PROPOSED });
    routes[`/invoices/${INVOICE.id}/mark-paid`] = () =>
      json({ data: { ok: true } });
    const onSuccess = vi.fn();
    renderSv(
      <PaymentBookingDialog
        open
        onOpenChange={() => {}}
        invoice={INVOICE}
        onSuccess={onSuccess}
      />,
    );

    const confirm = await screen.findByRole("button", {
      name: sv.invoice_payment_dialog.confirm_and_book,
    });
    await waitFor(() =>
      expect((confirm as HTMLButtonElement).disabled).toBe(false),
    );
    const proposal = sentBody("/invoices/payment-proposal");
    expect(proposal).toMatchObject({
      accountingMethod: "accrual",
      entityType: "aktiebolag",
      companyOreRounding: true,
      invoice: { id: INVOICE.id, invoice_number: "F-7", total: 1250 },
    });
    expect(screen.getAllByDisplayValue("1250")).toHaveLength(4);

    fireEvent.click(confirm);
    await waitFor(() => expect(onSuccess).toHaveBeenCalled());
    const booked = sentBody(`/invoices/${INVOICE.id}/mark-paid`);
    expect(booked.lines).toEqual([
      {
        account_number: "1930",
        debit_amount: 1250,
        credit_amount: 0,
        line_description: "Betalning faktura F-7",
      },
      {
        account_number: "1510",
        debit_amount: 0,
        credit_amount: 1250,
        line_description: "Betalning faktura F-7",
      },
    ]);
    expect(booked.force).toBeUndefined();
  });

  it("toasts the registry sentence when the proposal answers INVOICE_FX_RATE_MISSING, and closes", async () => {
    routes["/invoices/payment-proposal"] = () =>
      json(
        {
          error: {
            code: "INVOICE_FX_RATE_MISSING",
            message: "Fakturan är i utländsk valuta men saknar växelkurs.",
            message_en:
              "The invoice is in a foreign currency but has no exchange rate on file.",
          },
        },
        400,
      );
    const onOpenChange = vi.fn();
    renderSv(
      <PaymentBookingDialog
        open
        onOpenChange={onOpenChange}
        invoice={INVOICE}
        onSuccess={() => {}}
      />,
    );

    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        title: sv.invoice_payment_dialog.load_dialog_failed_title,
        description: getErrorEntry("INVOICE_FX_RATE_MISSING")?.message_sv,
        variant: "destructive",
      }),
    );
  });

  it("lists the likely duplicates mark-paid answers and books anyway with force", async () => {
    routes["/invoices/payment-proposal"] = () => json({ data: PROPOSED });
    let call = 0;
    routes[`/invoices/${INVOICE.id}/mark-paid`] = () =>
      call++ === 0
        ? json(
            {
              error: {
                code: "INVOICE_PAID_LIKELY_DUPLICATE",
                details: {
                  candidates: [
                    {
                      id: "tx-1",
                      date: "2026-11-20",
                      amount: 1250,
                      description: "BG 123",
                      merchant_name: null,
                      reference: null,
                      match_reason: "ocr_exact",
                      match_confidence: 1,
                    },
                  ],
                },
              },
            },
            409,
          )
        : json({ data: { ok: true } });
    renderSv(
      <PaymentBookingDialog
        open
        onOpenChange={() => {}}
        invoice={INVOICE}
        onSuccess={() => {}}
      />,
    );
    const confirm = await screen.findByRole("button", {
      name: sv.invoice_payment_dialog.confirm_and_book,
    });
    await waitFor(() =>
      expect((confirm as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.click(confirm);

    expect(
      await screen.findByText(sv.invoice_payment_dialog.duplicate_title),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.invoice_payment_dialog.link_transaction,
      }),
    );
    expect(router.push).toHaveBeenCalledWith("/transactions?highlight=tx-1");
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.invoice_payment_dialog.book_anyway,
      }),
    );
    await waitFor(() =>
      expect(calls(`/invoices/${INVOICE.id}/mark-paid`)).toHaveLength(2),
    );
    expect(sentBody(`/invoices/${INVOICE.id}/mark-paid`, 1).force).toBe(true);
  });
});

describe("LinkVoucherPicker", () => {
  it("lists GET /invoices/{id}/voucher-candidates and links the chosen one", async () => {
    routes[`/invoices/${INVOICE.id}/voucher-candidates`] = () =>
      json({
        data: {
          candidates: [
            {
              journal_entry_id: "je-1",
              voucher_series: "A",
              voucher_number: 12,
              entry_date: "2026-11-20",
              description: "Inbetalning",
              ar_credit_amount: 1250,
              currency: "SEK",
              period_locked: false,
              confidence: 0.95,
              match_reason: "Belopp och OCR",
            },
          ],
        },
      });
    routes[`/invoices/${INVOICE.id}/link-to-voucher`] = () =>
      json({ data: { reconciled_transaction_id: null } });
    const onLinked = vi.fn();
    renderSv(
      <LinkVoucherPicker
        invoiceId={INVOICE.id}
        invoiceCurrency="SEK"
        onLinked={onLinked}
        onCancel={() => {}}
      />,
    );

    fireEvent.click(await screen.findByText("A-12"));
    fireEvent.click(
      screen.getByRole("button", { name: sv.invoice_link_voucher.confirm }),
    );
    await waitFor(() => expect(onLinked).toHaveBeenCalled());
    expect(sentBody(`/invoices/${INVOICE.id}/link-to-voucher`)).toEqual({
      journal_entry_id: "je-1",
    });
  });
});

describe("RotRutLinkVoucherDialog", () => {
  it("lists the 1513 verifikat, shows the rounding and links the chosen one", async () => {
    const path = "/rot-rut/payout-requests/req-1/link-voucher";
    routes[path] = (init) =>
      init?.method === "POST"
        ? json({ data: { ok: true } })
        : json({
            data: [
              {
                journal_entry_id: "je-9",
                entry_date: "2026-11-02",
                voucher_series: "B",
                voucher_number: 3,
                description: "Utbetalning ROT",
                bank_amount: 5000,
                receivable_credit: 5000.4,
              },
            ],
          });
    const onLinked = vi.fn();
    renderSv(
      <RotRutLinkVoucherDialog
        request={{ id: "req-1", name: "Begäran 1", expected: 5000 }}
        onOpenChange={() => {}}
        onLinked={onLinked}
      />,
    );

    fireEvent.click(await screen.findByRole("radio"));
    expect(
      screen.getByText(sv.rot_rut_overview.link_voucher_rounding),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.rot_rut_overview.link_voucher_confirm,
      }),
    );
    await waitFor(() => expect(onLinked).toHaveBeenCalled());
    expect(calls(path).map((init) => init.method ?? "GET")).toEqual([
      "GET",
      "POST",
    ]);
    expect(sentBody(path, 1)).toEqual({ journal_entry_id: "je-9" });
  });
});

describe("RotRutPayoutDialog", () => {
  it("reads the eligible invoices and the requests, and generates a file for the selection", async () => {
    routes["/rot-rut/eligible?type=rot"] = () =>
      json({
        data: {
          eligible: [
            {
              invoice_id: "inv-1",
              invoice_number: "F-1",
              customer_name: "Anna",
              personnummer_last4: "1234",
              betalnings_datum: "2026-10-01",
              begart_belopp: 3000,
            },
          ],
          blocked: [],
          other_type_counts: {},
        },
      });
    routes["/rot-rut/payout-requests?type=rot"] = () => json({ data: [] });
    routes["/rot-rut/payout-file"] = () =>
      json({ data: { xml: "<x/>", file_name: "rot.xml", warnings: [] } });
    renderSv(<RotRutPayoutDialog open onOpenChange={() => {}} canWrite />);

    fireEvent.click(await screen.findByRole("checkbox"));
    fireEvent.click(
      screen.getByRole("button", { name: sv.invoices.rot_rut_generate_file }),
    );
    await waitFor(() => expect(calls("/rot-rut/payout-file")).toHaveLength(1));
    expect(sentBody("/rot-rut/payout-file")).toEqual({
      deduction_type: "rot",
      invoice_ids: ["inv-1"],
    });
  });
});

describe("NewRecurringScheduleDialog", () => {
  const SCHEDULE = {
    id: "sched-1",
    company_id: CUSTOMER.company_id,
    user_id: "user-1",
    customer_id: "33333333-3333-4333-8333-333333333333",
    name: "Månadsabonnemang",
    day_of_month: 15,
    interval_months: 1,
    send_hour: 8,
    payment_terms_days: 30,
    currency: "SEK",
    your_reference: null,
    our_reference: null,
    notes: null,
    period_start: null,
    default_dimensions: {},
    auto_send: false,
    status: "active",
    next_run_date: "2027-01-15",
    last_run_at: null,
    last_invoice_id: null,
    last_run_warning: null,
    generated_count: 0,
    created_at: "2026-01-01",
    updated_at: "2026-01-01",
    items: [
      {
        id: "item-1",
        schedule_id: "sched-1",
        sort_order: 0,
        line_type: "product",
        description: "Support",
        quantity: 1,
        unit: "st",
        unit_price: 1000,
        vat_rate: 25,
      },
    ],
  } as unknown as RecurringInvoiceSchedule;

  it("keeps an edited schedule's archived customer and saves with PATCH, without re-sending the run date", async () => {
    routes[`/customers/${SCHEDULE.customer_id}`] = () =>
      json({
        data: { ...CUSTOMER, id: SCHEDULE.customer_id, name: "Arkiverad AB" },
      });
    routes["/invoices/recurring/sched-1"] = () =>
      json({ data: { id: "sched-1" } });
    const onSaved = vi.fn();
    renderSv(
      <NewRecurringScheduleDialog
        open
        onOpenChange={() => {}}
        onSaved={onSaved}
        schedule={SCHEDULE}
      />,
    );

    expect(
      await screen.findByText(sv.invoice_recurring_new.edit_title),
    ).toBeTruthy();
    await waitFor(() =>
      expect(calls(`/customers/${SCHEDULE.customer_id}`)).toHaveLength(1),
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.invoice_recurring_new.save_changes,
      }),
    );
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    const [init] = calls("/invoices/recurring/sched-1");
    expect(init.method).toBe("PATCH");
    const body = sentBody("/invoices/recurring/sched-1");
    expect(body).toMatchObject({
      customer_id: SCHEDULE.customer_id,
      name: "Månadsabonnemang",
      day_of_month: 15,
      period_start: null,
      default_dimensions: {},
      items: [
        {
          line_type: "product",
          description: "Support",
          quantity: 1,
          unit: "st",
          unit_price: 1000,
          vat_rate: 25,
        },
      ],
    });
    expect(body).not.toHaveProperty("next_run_date");
    expect(body).not.toHaveProperty("run_date");
  });
});

describe("InvoiceReviewContent", () => {
  it("prints the per-rate VAT, the öre rounding and the rounded total", () => {
    renderSv(
      <InvoiceReviewContent
        customer={CUSTOMER}
        invoiceDate="2026-11-24"
        dueDate="2026-12-24"
        currency="SEK"
        items={[
          {
            description: "Arbete",
            quantity: 1,
            unit: "st",
            unit_price: 1000.3,
            vat_rate: 25,
          },
          {
            description: "Bok",
            quantity: 1,
            unit: "st",
            unit_price: 100,
            vat_rate: 6,
          },
          {
            description: "Rubrik",
            quantity: 0,
            unit: "",
            unit_price: 0,
            line_type: "text",
          },
        ]}
        subtotal={1100.3}
        vatAmount={256.08}
        total={1356.38}
        numberPreview="1001"
      />,
    );

    expect(screen.getByText("1001")).toBeTruthy();
    expect(
      screen.getByText(sv.invoice_review.vat_at_rate.replace("{rate}", "25")),
    ).toBeTruthy();
    expect(
      screen.getByText(sv.invoice_review.vat_at_rate.replace("{rate}", "6")),
    ).toBeTruthy();
    expect(screen.getByText(sv.invoice_review.ore_rounding)).toBeTruthy();
    expect(screen.getAllByText("Rubrik")).toHaveLength(2);
  });
});
