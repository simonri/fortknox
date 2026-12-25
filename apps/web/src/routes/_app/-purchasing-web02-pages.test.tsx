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
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FiscalScopeProvider } from "@/components/providers/FiscalScopeProvider";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as DetailRoute } from "@/routes/_app/supplier-invoices/$id";
import { Route as ListRoute } from "@/routes/_app/supplier-invoices/index";
import { Route as PaymentFilesRoute } from "@/routes/_app/supplier-invoices/payment-files";

/**
 * purchasing.web.02 (Accounted has no test rendering these pages): the supplier-invoice list, detail and betalfil
 * history pages mount against the API reads that replaced their fetch('/api/...') calls and show what those reads
 * return.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch,
  apiFetcher: (input: RequestInfo | URL) => apiFetch(String(input)),
}));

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
  };
});
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
// RecordHeader's crumb is a router Link; these mounts have no router.
const preloadRoute = vi.hoisted(() => vi.fn(async () => undefined));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  useRouter: () => ({ preloadRoute }),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
const search = vi.hoisted(() => ({ value: "" }));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(search.value),
  usePathname: () => "/supplier-invoices",
}));
const attestPolicyOn = vi.hoisted(() => ({ value: false }));
vi.mock("@/components/supplier-invoices/use-attest-policy-on", () => ({
  useAttestPolicyOn: () => attestPolicyOn.value,
}));
const push = vi.hoisted(() => vi.fn());
const replace = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push, replace, refresh: vi.fn() }),
}));
vi.mock("@/components/common/DetailPager", () => ({
  DetailPager: () => null,
}));
// EmptyState's action is a router Link; these mounts have no router.
vi.mock("@/components/ui/empty-state", () => ({
  EmptyState: ({ title }: { title: string }) => <p>{title}</p>,
  NotFoundState: ({ title }: { title: string }) => <p>{title}</p>,
  LoadError: ({ title, onRetry }: { title: string; onRetry: () => void }) => (
    <div>
      <p>{title}</p>
      <button type="button" onClick={onRetry}>
        retry-load
      </button>
    </div>
  ),
}));

const INVOICE = {
  id: "si-1",
  supplier_id: "sup-1",
  supplier: { id: "sup-1", name: "Derome AB", org_number: "556000-0001" },
  supplier_invoice_number: "4711",
  arrival_number: 12,
  invoice_date: "2026-03-01",
  due_date: "2026-03-31",
  created_at: "2026-03-02T08:00:00Z",
  status: "registered",
  approved_at: null,
  paid_at: null,
  bank_entered_at: null,
  is_credit_note: false,
  reverse_charge: false,
  currency: "SEK",
  subtotal: 1000,
  vat_amount: 250,
  total: 1250,
  paid_amount: 0,
  remaining_amount: 1250,
  ore_rounding: null,
  payment_reference: null,
  document_id: null,
  registration_journal_entry_id: "je-1",
  payment_journal_entry_id: null,
  notes: null,
  items: [
    {
      id: "item-1",
      description: "Virke",
      quantity: 1,
      unit: "st",
      unit_price: 1000,
      account_number: "4010",
      vat_rate: 0.25,
      line_total: 1000,
      vat_amount: 250,
      accrual_period_start: null,
      accrual_period_end: null,
      accrual_balance_account: null,
    },
  ],
  payments: [],
};

const BATCH = {
  id: "b1b2b3b4-0000-4000-8000-000000000001",
  created_at: "2026-03-10T09:00:00Z",
  item_count: 2,
  total_amount: 3000,
  status: "created",
  settled_count: 1,
};

function respond(path: string): { status: number; body: unknown } {
  if (path === "/supplier-invoices?status=all")
    return { status: 200, body: { data: [INVOICE] } };
  if (path === "/supplier-invoices?status=unsettled")
    return { status: 200, body: { data: [INVOICE] } };
  if (
    path === "/supplier-invoices/payment-batches?status=all&limit=50&offset=0"
  )
    return { status: 200, body: { data: [BATCH], count: 1 } };
  if (path === `/supplier-invoices/${INVOICE.id}`)
    return { status: 200, body: { data: INVOICE } };
  if (path === `/supplier-invoices/lifecycle?ids=${INVOICE.id}`)
    return {
      status: 200,
      body: {
        data: {
          stages: {
            [INVOICE.id]: {
              stage: "registered",
              approved_at: null,
              batch: null,
              paid: null,
              reconciled_through: null,
            },
          },
        },
      },
    };
  // Not served until purchasing.api.07: the page then has no attest panel.
  if (path === `/supplier-invoices/${INVOICE.id}/attestations`)
    return { status: 404, body: { error: { code: "NOT_FOUND" } } };
  if (path === "/settings")
    return { status: 200, body: { data: { accounting_method: "accrual" } } };
  return { status: 200, body: { data: [] } };
}

function serve() {
  apiFetch.mockImplementation(async (path: string) => {
    const { status, body } = respond(path);
    return new Response(JSON.stringify(body), { status });
  });
}

function mount(Page: React.ComponentType) {
  render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider
        locale="sv"
        messages={sv}
        onError={() => {}}
        timeZone="Europe/Stockholm"
      >
        <TooltipProvider>
          <FiscalScopeProvider>
            <Suspense>
              <Page />
            </Suspense>
          </FiscalScopeProvider>
        </TooltipProvider>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  push.mockReset();
  replace.mockReset();
  search.value = "";
  attestPolicyOn.value = false;
  vi.restoreAllMocks();
});

describe("/supplier-invoices", () => {
  const t = sv.supplier_invoices;

  type Row = Record<string, unknown> & { id: string };
  const row = (id: string, name: string, fields: Record<string, unknown>) => ({
    ...INVOICE,
    id,
    supplier: { id: `sup-${id}`, name },
    supplier_invoice_number: `nr-${id}`,
    ...fields,
  });

  /** Serves the list: the open invoices first, the whole register beside them, plus `over`'s own answers. */
  function serveList(
    all: Row[],
    over: (path: string, method: string) => unknown = () => undefined,
  ) {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      const own = over(path, init?.method ?? "GET");
      if (own !== undefined) {
        const answer = (await own) as { status: number; body: unknown };
        return new Response(JSON.stringify(answer.body), {
          status: answer.status,
        });
      }
      if (path === "/supplier-invoices?status=all")
        return new Response(JSON.stringify({ data: all }), { status: 200 });
      if (path === "/supplier-invoices?status=unsettled")
        return new Response(
          JSON.stringify({
            data: all.filter(
              (inv) =>
                !["paid", "credited", "reversed"].includes(String(inv.status)),
            ),
          }),
          { status: 200 },
        );
      const { status, body } = respond(path);
      return new Response(JSON.stringify(body), { status });
    });
  }

  async function open(query = "") {
    search.value = query;
    const Page = ListRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    await Page.preload?.();
    mount(Page);
  }

  const DUE = "2999-01-31";
  const REGISTER = [
    row("open", "Öppen AB", { due_date: DUE }),
    row("file", "Filen AB", {
      due_date: DUE,
      open_payment: {
        batch: { id: "b-1", created_at: "2026-03-10" },
        payment_order: null,
      },
    }),
    row("paid", "Betald AB", {
      status: "paid",
      paid_at: "2026-03-20",
      remaining_amount: 0,
      payment_reference: "5501 2233",
    }),
  ];

  it("opens on Att hantera, with the payment that already covers a row on it", async () => {
    serveList(REGISTER);
    await open();
    expect(await screen.findByText("Öppen AB")).toBeTruthy();
    expect(screen.getByText("Filen AB")).toBeTruthy();
    expect(screen.getByText(t.in_batch_chip)).toBeTruthy();
    // Settled invoices are one choice away.
    expect(screen.queryByText("Betald AB")).toBeNull();
    // No attest policy: a registered invoice is ready to pay, and nothing asks for Attestera.
    expect(
      screen.getAllByText(t.status_registered_to_pay, { selector: "td *" })
        .length,
    ).toBe(2);
    expect(screen.queryByText(t.approve)).toBeNull();
  });

  it("opens the tab ?tab= names", async () => {
    serveList(REGISTER);
    await open("tab=paid");
    expect(await screen.findByText("Betald AB")).toBeTruthy();
    expect(screen.queryByText("Öppen AB")).toBeNull();
  });

  it("paints the open invoices before the whole register has landed", async () => {
    let land: (answer: { status: number; body: unknown }) => void = () => {};
    const whole = new Promise((resolve) => {
      land = resolve;
    });
    serveList(REGISTER, (path) =>
      path === "/supplier-invoices?status=all" ? whole : undefined,
    );
    await open("tab=all");
    expect(await screen.findByText("Öppen AB")).toBeTruthy();
    expect(screen.getByText(t.history_loading)).toBeTruthy();
    expect(screen.queryByText("Betald AB")).toBeNull();
    land({ status: 200, body: { data: REGISTER } });
    expect(await screen.findByText("Betald AB")).toBeTruthy();
    expect(screen.queryByText(t.history_loading)).toBeNull();
  });

  it("offers Attestera on an unattested row when the company attests", async () => {
    attestPolicyOn.value = true;
    serveList(REGISTER);
    await open();
    expect((await screen.findAllByText(t.approve)).length).toBe(2);
  });

  it("finds a paid invoice by its OCR and says it is outside the view", async () => {
    serveList(REGISTER);
    await open();
    await screen.findByText("Öppen AB");
    fireEvent.change(screen.getByPlaceholderText(t.search_placeholder), {
      target: { value: "55012233" },
    });
    expect(screen.queryByText("Öppen AB")).toBeNull();
    fireEvent.click(await screen.findByText(t.show_all));
    expect(await screen.findByText("Betald AB")).toBeTruthy();
    // Found by the reference alone: the row says why it is here.
    expect(
      screen.getAllByText(
        t.search_hit_reference.replace("{reference}", "5501 2233"),
      ).length,
    ).toBeGreaterThan(0);
  });

  it("opens the invoice when a row is clicked, warming its route on the press", async () => {
    serveList(REGISTER);
    await open();
    const cell = await screen.findByText("Öppen AB");
    fireEvent.mouseDown(cell);
    expect(preloadRoute).toHaveBeenCalledWith({
      to: "/supplier-invoices/$id",
      params: { id: "open" },
    });
    fireEvent.click(cell);
    expect(push).toHaveBeenCalledWith("/supplier-invoices/open");
  });

  it("shows the empty state when there are no invoices", async () => {
    serveList([]);
    await open();
    expect(await screen.findByText(t.empty_title)).toBeTruthy();
  });

  it("says nothing is left to handle when every invoice is settled", async () => {
    serveList(REGISTER.slice(2));
    await open();
    expect(await screen.findByText(t.empty_outstanding_title)).toBeTruthy();
  });

  it("says the read failed, and Försök igen reads again", async () => {
    let up = false;
    serveList(REGISTER, () =>
      up ? undefined : { status: 500, body: { error: "x" } },
    );
    await open();
    expect(await screen.findByText(t.load_failed_title)).toBeTruthy();
    up = true;
    fireEvent.click(screen.getByText("retry-load"));
    expect(await screen.findByText("Öppen AB")).toBeTruthy();
  });
});

describe("/supplier-invoices/$id", () => {
  const t = sv.supplier_invoice_detail;

  type Answer = { status: number; body: unknown };

  /** Serves the page's reads, with `over` answering first (path and method). */
  function serveDetail(
    over: (path: string, method: string, body: unknown) => Answer | null = () =>
      null,
  ) {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      const sent = init?.body ? JSON.parse(String(init.body)) : null;
      const answer = over(path, init?.method ?? "GET", sent) ?? respond(path);
      return new Response(JSON.stringify(answer.body), {
        status: answer.status,
      });
    });
  }

  const isRead = (path: string, method: string) =>
    path === `/supplier-invoices/${INVOICE.id}` && method === "GET";

  const invoice =
    (fields: Record<string, unknown>) => (path: string, method: string) =>
      isRead(path, method)
        ? { status: 200, body: { data: { ...INVOICE, ...fields } } }
        : null;

  function sentTo(path: string, method: string): unknown[] {
    return apiFetch.mock.calls
      .filter(([p, init]) => p === path && init?.method === method)
      .map(([, init]) => (init.body ? JSON.parse(String(init.body)) : null));
  }

  async function open(id: string = INVOICE.id) {
    vi.spyOn(DetailRoute, "useParams").mockReturnValue({ id } as never);
    const Page = DetailRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    await Page.preload?.();
    mount(Page);
  }

  it("renders the invoice GET /supplier-invoices/{id} returns, and its lifecycle strip", async () => {
    serveDetail();
    await open();

    expect(await screen.findByText("Leverantörsfaktura 4711")).toBeTruthy();
    expect(screen.getAllByText("Virke").length).toBe(2);
    await waitFor(() =>
      expect(apiFetch.mock.calls.map(([p]) => String(p))).toContain(
        `/supplier-invoices/lifecycle?ids=${INVOICE.id}`,
      ),
    );
    // The registered cell carries its date; no attest policy, so no Attesterad step and no Attestera.
    const registered = await screen.findByText(
      sv.supplier_invoices.stage_registered,
    );
    expect(registered.parentElement?.textContent).toContain("2026-03-02");
    expect(screen.queryByText(sv.supplier_invoices.stage_approved)).toBeNull();
    expect(screen.queryByText(t.approve)).toBeNull();
    expect(
      screen.getAllByText(sv.supplier_invoices.status_registered_to_pay).length,
    ).toBeGreaterThan(0);
  });

  it("shows not-found when the invoice is gone", async () => {
    serveDetail((path, method) =>
      path === "/supplier-invoices/missing" && method === "GET"
        ? { status: 404, body: { error: { code: "NOT_FOUND", message: "x" } } }
        : null,
    );
    await open("missing");
    expect(await screen.findByText(t.not_found)).toBeTruthy();
  });

  it("says a failed read failed, and reads again on retry", async () => {
    let failing = true;
    serveDetail((path, method) =>
      failing && isRead(path, method)
        ? { status: 500, body: { error: { code: "INTERNAL", message: "x" } } }
        : null,
    );
    await open();
    expect(await screen.findByText(t.load_failed_title)).toBeTruthy();
    expect(screen.queryByText(t.not_found)).toBeNull();
    failing = false;
    fireEvent.click(screen.getByText("retry-load"));
    expect(await screen.findByText("Leverantörsfaktura 4711")).toBeTruthy();
  });

  it("confirms Bokför with the registration date before it posts", async () => {
    serveDetail(
      invoice({
        registration_journal_entry_id: null,
        // An EU goods acquisition is dated on the 15th of the month after its delivery at the latest.
        invoice_date: "2026-03-20",
        delivery_date: "2026-01-10",
        reverse_charge: true,
        reverse_charge_kind: "eu_goods",
        supplier: { ...INVOICE.supplier, supplier_type: "eu_business" },
      }),
    );
    await open();
    fireEvent.click(await screen.findByText(t.book_action));
    expect(
      await screen.findByText(
        t.book_confirm_description.replace("{date}", "2026-02-15"),
      ),
    ).toBeTruthy();
    const book = `/supplier-invoices/${INVOICE.id}/book`;
    expect(sentTo(book, "POST")).toEqual([]);
    const buttons = screen.getAllByRole("button", { name: t.book_action });
    fireEvent.click(buttons[buttons.length - 1]);
    await waitFor(() => expect(sentTo(book, "POST")).toHaveLength(1));
  });

  it("opens the credit confirm on arrival with ?action=credit and drops the parameter", async () => {
    search.value = "action=credit";
    serveDetail(invoice({ status: "approved", approved_at: "2026-03-03" }));
    await open();
    expect(await screen.findByText(t.credit_confirm_description)).toBeTruthy();
    expect(replace).toHaveBeenCalledWith(`/supplier-invoices/${INVOICE.id}`, {
      scroll: false,
    });
  });

  it("says a deferring company's unbooked invoice is booked first when credited", async () => {
    search.value = "action=credit";
    const unbooked = invoice({
      status: "approved",
      registration_journal_entry_id: null,
    });
    serveDetail((path, method) =>
      path === "/settings"
        ? {
            status: 200,
            body: {
              data: {
                accounting_method: "accrual",
                defer_invoice_booking: true,
              },
            },
          }
        : unbooked(path, method),
    );
    await open();
    expect(
      await screen.findByText(t.credit_confirm_description_books_first),
    ).toBeTruthy();
  });

  it("sends auto_debit when Dras automatiskt is ticked, and leaves the betalfil out once it is set", async () => {
    let autoDebit = false;
    serveDetail((path, method, body) => {
      if (path !== `/supplier-invoices/${INVOICE.id}`) return null;
      if (method === "PUT")
        autoDebit = (body as { auto_debit: boolean }).auto_debit;
      return {
        status: 200,
        body: { data: { ...INVOICE, auto_debit: autoDebit } },
      };
    });
    await open();
    await screen.findByText("Leverantörsfaktura 4711");
    // Two ways to pay share the split button: the file is its face.
    expect(screen.getByText(t.add_to_payment_file)).toBeTruthy();
    fireEvent.click(await screen.findByLabelText(t.auto_debit_aria));
    await waitFor(() =>
      expect(sentTo(`/supplier-invoices/${INVOICE.id}`, "PUT")).toEqual([
        { auto_debit: true },
      ]),
    );
    await waitFor(() =>
      expect(screen.queryByText(t.add_to_payment_file)).toBeNull(),
    );
    expect(screen.getByText(t.mark_paid)).toBeTruthy();
  });

  it("unlinks an existing verifikat only from the payment row the server marks", async () => {
    const payment = {
      id: "pay-1",
      amount: 500,
      currency: "SEK",
      payment_date: "2026-03-10",
      journal_entry_id: "je-9",
      notes: null,
    };
    serveDetail(
      invoice({
        status: "partially_paid",
        payments: [
          { ...payment, can_unlink_voucher: true },
          { ...payment, id: "pay-2" },
        ],
      }),
    );
    await open();
    const unlink = await screen.findAllByText(t.unlink_voucher_action);
    expect(unlink).toHaveLength(1);
    fireEvent.click(unlink[0]);
    await screen.findByText(t.unlink_voucher_confirm_title);
    const confirm = screen.getAllByText(t.unlink_voucher_confirm_label);
    fireEvent.click(confirm[confirm.length - 1]);
    await waitFor(() =>
      expect(
        sentTo(`/supplier-invoices/${INVOICE.id}/unlink-voucher`, "POST"),
      ).toEqual([{ payment_id: "pay-1" }]),
    );
  });

  it("moves the due date through PUT /supplier-invoices/{id}", async () => {
    serveDetail(invoice({ status: "overdue" }));
    await open();
    fireEvent.click(await screen.findByLabelText(t.due_date_dialog_title));
    const field = document.querySelector("#supplier-invoice-due-date");
    expect((field as HTMLInputElement).value).toBe("2026-03-31");
    fireEvent.change(field as HTMLInputElement, {
      target: { value: "2099-01-31" },
    });
    expect(await screen.findByText(t.due_date_no_longer_overdue)).toBeTruthy();
    fireEvent.click(screen.getByText(sv.common.save));
    await waitFor(() =>
      expect(sentTo(`/supplier-invoices/${INVOICE.id}`, "PUT")).toEqual([
        { due_date: "2099-01-31" },
      ]),
    );
  });

  it("adds the OCR, and says when it fails the check digit", async () => {
    serveDetail();
    await open();
    fireEvent.click(await screen.findByText(t.ocr_add));
    const field = document.querySelector(
      "#payment-reference",
    ) as HTMLInputElement;
    fireEvent.change(field, { target: { value: "1234" } });
    expect(await screen.findByText(t.ocr_not_valid)).toBeTruthy();
    fireEvent.change(field, { target: { value: "12344" } });
    await waitFor(() => expect(screen.queryByText(t.ocr_not_valid)).toBeNull());
    fireEvent.click(screen.getByText(sv.common.save));
    await waitFor(() =>
      expect(sentTo(`/supplier-invoices/${INVOICE.id}`, "PUT")).toEqual([
        { payment_reference: "12344" },
      ]),
    );
  });

  describe("Markera som betald", () => {
    const PAY = `/supplier-invoices/${INVOICE.id}/mark-paid`;
    const PREVIEW = {
      entry_type: "clearing",
      invoice_already_booked: true,
      accounting_method: "accrual",
      paid_sek: 1250.5,
      lines: [
        {
          account_number: "2440",
          debit_amount: 1250.5,
          credit_amount: 0,
          description: "Betalning 4711",
        },
        {
          account_number: "1930",
          debit_amount: 0,
          credit_amount: 1250.5,
          description: "Betalning 4711",
        },
      ],
    };

    async function openPay(
      over: (path: string, method: string) => Answer | null,
    ) {
      const base = invoice({
        status: "partially_paid",
        remaining_amount: 1250.5,
      });
      serveDetail(
        (path, method) =>
          over(path, method) ??
          (path.startsWith(`${PAY}/preview?`)
            ? { status: 200, body: PREVIEW }
            : base(path, method)),
      );
      await open();
      // Part paid: past the file, so Markera som betald is the only way to pay.
      fireEvent.click(await screen.findByRole("button", { name: t.mark_paid }));
      await screen.findByText(t.pay_dialog_title);
    }

    it("opens at what is owed with a decimal comma and posts the amount as a number", async () => {
      await openPay((path, method) =>
        path === PAY && method === "POST"
          ? { status: 200, body: { status: "paid" } }
          : null,
      );
      const amount = document.querySelector(
        "#payment-amount",
      ) as HTMLInputElement;
      expect(amount.value).toBe("1250,50");
      const register = screen.getByText(t.register_payment);
      await waitFor(() =>
        expect((register as HTMLButtonElement).disabled).toBe(false),
      );
      fireEvent.click(register);
      await waitFor(() => expect(sentTo(PAY, "POST")).toHaveLength(1));
      expect(sentTo(PAY, "POST")[0]).toMatchObject({
        amount: 1250.5,
        payment_account: "1930",
      });
      expect(sentTo(PAY, "POST")[0]).not.toHaveProperty("lines");
    });

    it("shows the preview's refusal in place of the rows", async () => {
      await openPay((path) =>
        path.startsWith(`${PAY}/preview?`)
          ? {
              status: 422,
              body: {
                error: {
                  code: "SI_PAID_SEK_UNRESOLVED",
                  message: "Kursen saknas.",
                },
              },
            }
          : null,
      );
      expect(
        await screen.findByText(t.preview_use_existing_voucher),
      ).toBeTruthy();
    });

    it("holds a likely duplicate until it is booked anyway", async () => {
      await openPay((path, method) =>
        path === PAY && method === "POST"
          ? {
              status: 409,
              body: {
                error: {
                  code: "SI_PAID_LIKELY_DUPLICATE",
                  message: "x",
                  details: {
                    candidates: [
                      {
                        id: "tx-1",
                        date: "2026-03-09",
                        amount: -1250.5,
                        description: "DEROME",
                        merchant_name: null,
                      },
                    ],
                  },
                },
              },
            }
          : null,
      );
      const register = screen.getByText(t.register_payment);
      await waitFor(() =>
        expect((register as HTMLButtonElement).disabled).toBe(false),
      );
      fireEvent.click(register);
      expect(await screen.findByText(t.duplicate_payment_title)).toBeTruthy();
      expect(screen.getByText("DEROME")).toBeTruthy();
      fireEvent.click(screen.getByText(t.create_voucher_anyway));
      await waitFor(() => expect(sentTo(PAY, "POST")).toHaveLength(2));
      expect(sentTo(PAY, "POST")[0]).not.toHaveProperty("force");
      expect(sentTo(PAY, "POST")[1]).toMatchObject({ force: true });
    });
  });
});

describe("/supplier-invoices/payment-files", () => {
  it("lists the batches GET /supplier-invoices/payment-batches?status=all returns", async () => {
    serve();
    const Page = PaymentFilesRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    await Page.preload?.();
    mount(Page);

    expect(
      await screen.findByText(
        sv.supplier_payment_files.settled_count
          .replace("{settled}", "1")
          .replace("{total}", "2"),
      ),
    ).toBeTruthy();
    expect(apiFetch.mock.calls.map(([p]) => String(p))).toContain(
      "/supplier-invoices/payment-batches?status=all&limit=50&offset=0",
    );
  });

  const t = sv.supplier_payment_files;
  const ITEM = {
    id: "bi-1",
    supplier_invoice_id: INVOICE.id,
    payee_name: "Derome AB",
    reference: "4711",
    payment_date: "2026-03-31",
    amount: 1250,
    invoice: {
      id: INVOICE.id,
      status: "registered",
      remaining_amount: 1250,
      supplier_invoice_number: "4711",
      arrival_number: 12,
    },
  };

  async function openWith(
    over: (path: string, method: string) => [number, unknown] | null,
  ) {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      const own = over(path, init?.method ?? "GET");
      const { status, body } = own
        ? { status: own[0], body: own[1] }
        : respond(path);
      return new Response(JSON.stringify(body), { status });
    });
    const Page = PaymentFilesRoute.options.component;
    if (!Page) return;
    await Page.preload?.();
    mount(Page);
  }

  const listed = () =>
    screen.findByText(
      t.settled_count.replace("{settled}", "1").replace("{total}", "2"),
    );

  it("says the list could not be read, and reads it again on request", async () => {
    let up = false;
    await openWith(() => (up ? null : [500, { error: "x" }]));
    const retry = await screen.findByText("retry-load");
    up = true;
    fireEvent.click(retry);
    expect(await listed()).toBeTruthy();
  });

  it("pages older files in under Ladda fler", async () => {
    const path = "/supplier-invoices/payment-batches?status=all&limit=";
    const page = Array.from({ length: 50 }, (_, i) => ({
      ...BATCH,
      id: `b-${i}`,
    }));
    await openWith((p) =>
      p === `${path}50&offset=0`
        ? [200, { data: page, count: 51 }]
        : p === `${path}100&offset=0`
          ? [200, { data: [...page, { ...BATCH, item_count: 7 }], count: 51 }]
          : null,
    );
    fireEvent.click(await screen.findByText(sv.common.load_more));
    expect(
      await screen.findByText(
        t.settled_count.replace("{settled}", "1").replace("{total}", "7"),
      ),
    ).toBeTruthy();
    expect(screen.queryByText(sv.common.load_more)).toBeNull();
  });

  it("says the file is gone when its detail answers 404", async () => {
    await openWith((p) =>
      p === `/supplier-invoices/payment-batches/${BATCH.id}`
        ? [404, { error: { code: "NOT_FOUND" } }]
        : null,
    );
    fireEvent.click(await listed());
    expect(await screen.findByText(t.detail_not_found)).toBeTruthy();
  });

  it("keeps the server's refusal in the cancel dialog", async () => {
    await openWith((p, method) =>
      p.endsWith("/cancel") && method === "POST"
        ? [409, { error: { code: "X", message: "Filen är redan betald." } }]
        : null,
    );
    fireEvent.click(await screen.findByText(t.cancel_batch));
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByText(
        t.cancel_confirm_action,
      ),
    );
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Filen är redan betald.",
    );
    expect(screen.getByText(t.cancel_confirm_body)).toBeTruthy();
  });

  it("lists each invoice Markera alla could not book with the server's reason", async () => {
    await openWith((p) => {
      if (p === `/supplier-invoices/payment-batches/${BATCH.id}`)
        return [200, { data: { ...BATCH, items: [ITEM] } }];
      if (p === `/supplier-invoices/${INVOICE.id}/mark-paid`)
        return [400, { error: { code: "X", message: "Perioden är låst." } }];
      return null;
    });
    fireEvent.click(await listed());
    fireEvent.click(await screen.findByRole("button", { name: /Markera/ }));
    expect(await screen.findByText("Derome AB · 4711")).toBeTruthy();
    expect(screen.getByText(/Perioden är låst\./)).toBeTruthy();
  });

  it("shows the empty state when there are no batches", async () => {
    apiFetch.mockImplementation(
      async () => new Response(JSON.stringify({ data: [] }), { status: 200 }),
    );
    const Page = PaymentFilesRoute.options.component;
    if (!Page) return;
    await Page.preload?.();
    mount(Page);
    expect(
      await screen.findByText(sv.supplier_payment_files.empty_title),
    ).toBeTruthy();
  });
});
