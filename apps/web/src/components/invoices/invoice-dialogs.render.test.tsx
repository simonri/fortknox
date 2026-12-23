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
import LinkVoucherPicker from "@/components/invoices/LinkVoucherPicker";
import NewRecurringScheduleDialog from "@/components/invoices/NewRecurringScheduleDialog";
import PaymentBookingDialog from "@/components/invoices/PaymentBookingDialog";
import RotRutLinkVoucherDialog from "@/components/invoices/RotRutLinkVoucherDialog";
import RotRutPayoutDialog from "@/components/invoices/RotRutPayoutDialog";
import type { InvoiceWithRelations } from "@/components/invoices/types";
import { getErrorEntry } from "@/lib/errors/structured-errors";
import { makeInvoice } from "@/lib/invoices/test-helpers";
import sv from "@/messages/sv.json";
import type { Article, Customer, RecurringInvoiceSchedule } from "@/types";

/**
 * invoicing.web.05 (Accounted has no test of these five components): each mounts open, reads what it read in Accounted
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
const ARTICLES = vi.hoisted(() => [] as Article[]);
const useCustomers = vi.hoisted(() => vi.fn());
vi.mock("@/lib/reference-data/hooks", () => ({
  useCustomers,
  useArticles: () => ({ articles: ARTICLES, isLoading: false, error: null }),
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
  usePaymentBankLedger: () => "1940",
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
  ARTICLES.length = 0;
  useCustomers.mockReset();
  useCustomers.mockReturnValue({
    customers: CUSTOMERS,
    isLoading: false,
    error: null,
  });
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
    routes[`/invoices/${INVOICE.id}/mark-paid`] = (init) =>
      json({
        data: init?.method === "POST" ? { ok: true } : { carried_sek: 1251 },
      });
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
      // The invoice names no account: the company's primary takes the money.
      paymentAccount: "1940",
      invoice: {
        id: INVOICE.id,
        invoice_number: "F-7",
        total: 1250,
        carried_sek: 1251,
      },
    });
    expect(screen.getAllByDisplayValue("1250,00")).toHaveLength(2);

    fireEvent.click(confirm);
    await waitFor(() => expect(onSuccess).toHaveBeenCalled());
    const booked = sentBody(`/invoices/${INVOICE.id}/mark-paid`, 1);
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
    routes[`/invoices/${INVOICE.id}/mark-paid`] = (init) =>
      init?.method !== "POST"
        ? json({ error: "boom" }, 500)
        : call++ === 0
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
      expect(calls(`/invoices/${INVOICE.id}/mark-paid`)).toHaveLength(3),
    );
    expect(sentBody(`/invoices/${INVOICE.id}/mark-paid`, 2).force).toBe(true);
    // The ledger read failed: the proposal clears at the invoice's own figure.
    expect(
      (
        sentBody("/invoices/payment-proposal").invoice as {
          carried_sek: unknown;
        }
      ).carried_sek,
    ).toBeNull();
  });
});

describe("LinkVoucherPicker", () => {
  const CANDIDATES_PATH = `/invoices/${INVOICE.id}/voucher-candidates`;
  const LINK_PATH = `/invoices/${INVOICE.id}/link-to-voucher`;
  const CANDIDATE = {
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
  };
  const t = sv.invoice_link_voucher;

  function openPicker(onLinked = vi.fn()) {
    routes[LINK_PATH] = () =>
      json({ data: { reconciled_transaction_id: null } });
    renderSv(
      <LinkVoucherPicker
        invoiceId={INVOICE.id}
        invoiceCurrency="SEK"
        onLinked={onLinked}
        onCancel={() => {}}
      />,
    );
    return onLinked;
  }

  it("lists GET /invoices/{id}/voucher-candidates and links the chosen one", async () => {
    routes[CANDIDATES_PATH] = () => json({ data: { candidates: [CANDIDATE] } });
    const onLinked = openPicker();

    fireEvent.click(await screen.findByText("A12"));
    fireEvent.click(screen.getByRole("button", { name: t.confirm }));
    await waitFor(() => expect(onLinked).toHaveBeenCalled());
    expect(sentBody(LINK_PATH)).toEqual({ journal_entry_id: "je-1" });
  });

  it("proposes the invoice's share of a verifikat that settles several, and sends the amount typed", async () => {
    routes[CANDIDATES_PATH] = () =>
      json({
        data: {
          candidates: [
            {
              ...CANDIDATE,
              ar_credit_amount: 8000,
              already_linked: 2000,
              link_amount: 1250,
            },
          ],
        },
      });
    const onLinked = openPicker();

    fireEvent.click(await screen.findByText("A12"));
    const amount = screen.getByLabelText(t.amount_label) as HTMLInputElement;
    expect(amount.value).toBe("1250,00");
    const confirm = screen.getByRole("button", {
      name: t.confirm,
    }) as HTMLButtonElement;

    fireEvent.change(amount, { target: { value: "1250,01" } });
    expect(confirm.disabled).toBe(true);
    fireEvent.change(amount, { target: { value: "700,50" } });
    expect(confirm.disabled).toBe(false);
    fireEvent.click(confirm);
    await waitFor(() => expect(onLinked).toHaveBeenCalled());
    expect(sentBody(LINK_PATH)).toEqual({
      journal_entry_id: "je-1",
      amount: 700.5,
    });
  });

  it("looks a verifikat up by its number when the suggestions do not hold it", async () => {
    routes[CANDIDATES_PATH] = () => json({ data: { candidates: [CANDIDATE] } });
    routes[`${CANDIDATES_PATH}?voucher=A-88`] = () =>
      json({
        data: {
          candidates: [
            { ...CANDIDATE, journal_entry_id: "je-88", voucher_number: 88 },
          ],
        },
      });
    const onLinked = openPicker();

    await screen.findByText("A12");
    const search = screen.getByPlaceholderText(t.search_placeholder);
    fireEvent.change(search, { target: { value: "a 12" } });
    expect(screen.getByText("A12")).toBeTruthy();
    fireEvent.change(search, { target: { value: "a88" } });
    fireEvent.click(await screen.findByText("A88"));
    expect(screen.queryByText("A12")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: t.confirm }));
    await waitFor(() => expect(onLinked).toHaveBeenCalled());
    expect(sentBody(LINK_PATH)).toEqual({ journal_entry_id: "je-88" });
    expect(calls(`${CANDIDATES_PATH}?voucher=A-12`)).toHaveLength(0);
  });

  it("says the candidates could not be read, and reads them again on retry", async () => {
    openPicker();
    const retry = await screen.findByRole("button", {
      name: sv.common.retry,
    });
    expect(screen.queryByText(t.empty_title)).toBeNull();

    routes[CANDIDATES_PATH] = () => json({ data: { candidates: [CANDIDATE] } });
    fireEvent.click(retry);
    expect(await screen.findByText("A12")).toBeTruthy();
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
                receivable_credit: 1250.4,
                share_credit: 3750,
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
    // Covered: 1513 plus the share the two steps book as revenue and moms.
    expect(screen.getByRole("radio").textContent).toMatch(/5\s000,40/);
    expect(
      screen.getByText(sv.rot_rut_overview.link_voucher_share),
    ).toBeTruthy();
    expect(
      screen.getByText(sv.rot_rut_overview.link_voucher_rounding)
        .nextElementSibling?.textContent,
    ).toMatch(/^0,40/);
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

  it("says the candidates could not be read, and reads them again on retry", async () => {
    const path = "/rot-rut/payout-requests/req-1/link-voucher";
    let reads = 0;
    routes[path] = () =>
      reads++ === 0 ? json({ error: "boom" }, 500) : json({ data: [] });
    renderSv(
      <RotRutLinkVoucherDialog
        request={{ id: "req-1", name: "Begäran 1", expected: 5000 }}
        onOpenChange={() => {}}
        onLinked={() => {}}
      />,
    );
    await screen.findByText(sv.rot_rut_overview.link_voucher_load_failed);
    expect(toastMock).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    await screen.findByText(sv.rot_rut_overview.link_voucher_empty);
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

  function gronTeknik(installationsPerInvoice: number[]) {
    routes["/rot-rut/eligible?type=gron_teknik"] = () =>
      json({
        data: {
          eligible: installationsPerInvoice.map((count, index) => ({
            invoice_id: `inv-${index + 1}`,
            invoice_number: `F-${index + 1}`,
            customer_name: "Anna",
            personnummer_last4: "1234",
            betalnings_datum: "2026-10-01",
            begart_belopp: 3000,
            property: { fastighet: "Vasastan 1:2" },
            installations: Array.from({ length: count }, (_, i) => ({
              work_type: `type-${i}`,
              label: "Solceller",
              antal_timmar: 8,
              kostnad: 20000,
              begart_belopp: 3000,
              betalt_belopp: 17000,
            })),
          })),
          blocked: [],
          other_type_counts: {},
        },
      });
    routes["/rot-rut/payout-requests?type=gron_teknik"] = () =>
      json({ data: [] });
    routes["/rot-rut/payout-file"] = () =>
      json({ data: { xml: "<x/>", file_name: "gt.xml", warnings: [] } });
  }

  it("generates the grön teknik file, opened on an invoice that is already selected", async () => {
    gronTeknik([1, 1]);
    renderSv(
      <RotRutPayoutDialog
        open
        onOpenChange={() => {}}
        canWrite
        initialType="gron_teknik"
        focusInvoiceId="inv-2"
      />,
    );
    const boxes = await screen.findAllByRole("checkbox");
    expect(boxes.map((box) => box.getAttribute("aria-checked"))).toEqual([
      "false",
      "true",
    ]);
    fireEvent.click(
      screen.getByRole("button", { name: sv.invoices.rot_rut_generate_file }),
    );
    await waitFor(() => expect(calls("/rot-rut/payout-file")).toHaveLength(1));
    expect(sentBody("/rot-rut/payout-file")).toEqual({
      deduction_type: "gron_teknik",
      invoice_ids: ["inv-2"],
    });
  });

  it("counts a grön teknik invoice as one ärende per installation against the file's 100", async () => {
    gronTeknik([60, 40, 1]);
    renderSv(
      <RotRutPayoutDialog
        open
        onOpenChange={() => {}}
        canWrite
        initialType="gron_teknik"
      />,
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: sv.invoices.rot_rut_select_all,
      }),
    );
    const boxes = screen.getAllByRole("checkbox") as HTMLButtonElement[];
    expect(boxes.map((box) => box.getAttribute("aria-checked"))).toEqual([
      "true",
      "true",
      "false",
    ]);
    expect(boxes[2].disabled).toBe(true);
  });

  it("says the list could not be read, and reads it again on retry", async () => {
    renderSv(<RotRutPayoutDialog open onOpenChange={() => {}} canWrite />);
    await screen.findByText(sv.invoices.rot_rut_load_failed_title);
    expect(toastMock).not.toHaveBeenCalled();
    routes["/rot-rut/eligible?type=rot"] = () =>
      json({ data: { eligible: [], blocked: [] } });
    routes["/rot-rut/payout-requests?type=rot"] = () => json({ data: [] });
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    await screen.findByText(sv.invoices.rot_rut_no_eligible_title);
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
    expect(useCustomers).toHaveBeenCalledWith({
      keepId: SCHEDULE.customer_id,
    });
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

  it("shows what the last run left for the person, and keeps a line's article on save", async () => {
    const articleId = "55555555-5555-4555-8555-555555555555";
    routes["/invoices/recurring/sched-1"] = () =>
      json({ data: { id: "sched-1" } });
    const onSaved = vi.fn();
    renderSv(
      <NewRecurringScheduleDialog
        open
        onOpenChange={() => {}}
        onSaved={onSaved}
        schedule={{
          ...SCHEDULE,
          last_run_warning: "Fakturan kunde inte skickas.",
          items: SCHEDULE.items?.map((item) => ({
            ...item,
            article_id: articleId,
          })),
        }}
      />,
    );

    expect(
      await screen.findByText("Fakturan kunde inte skickas."),
    ).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.invoice_recurring_new.save_changes,
      }),
    );
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(sentBody("/invoices/recurring/sched-1").items).toEqual([
      expect.objectContaining({ article_id: articleId, vat_rate: 25 }),
    ]);
  });

  it("fills a line from the picked article and follows the article's VAT rate", async () => {
    ARTICLES.push({
      id: "55555555-5555-4555-8555-555555555555",
      article_number: "10",
      name: "Supportavtal",
      unit: "mån",
      price_excl_vat: 450,
      vat_rate: 25,
      active: true,
    } as unknown as Article);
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

    fireEvent.click(
      await screen.findByRole("combobox", {
        name: sv.invoice_editor.article_label,
      }),
    );
    fireEvent.pointerDown(await screen.findByText(/Supportavtal/));
    fireEvent.click(
      screen.getByRole("button", {
        name: sv.invoice_recurring_new.save_changes,
      }),
    );
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(sentBody("/invoices/recurring/sched-1").items).toEqual([
      expect.objectContaining({
        article_id: "55555555-5555-4555-8555-555555555555",
        description: "Supportavtal",
        unit: "mån",
        unit_price: 450,
        vat_rate: null,
      }),
    ]);
  });

  it("moves a new schedule's first run to next month when the day already passed", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-10-11T10:00:00Z"));
    try {
      renderSv(
        <NewRecurringScheduleDialog
          open
          onOpenChange={() => {}}
          onSaved={() => {}}
        />,
      );
      const runDate = document.querySelector<HTMLInputElement>("#run_date");
      const day = document.querySelector<HTMLInputElement>("#day_of_month");
      if (!runDate || !day) throw new Error("date fields missing");
      expect(runDate.value).toBe("2026-10-15");
      fireEvent.change(day, { target: { value: "1" } });
      await waitFor(() => expect(runDate.value).toBe("2026-11-01"));

      // A later month the user picked is kept when the day changes.
      fireEvent.change(runDate, { target: { value: "2027-02-01" } });
      fireEvent.change(day, { target: { value: "20" } });
      await waitFor(() => expect(runDate.value).toBe("2027-02-20"));
    } finally {
      vi.useRealTimers();
    }
  });
});
