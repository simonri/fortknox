// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { type AnchorHTMLAttributes, Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as AutogiroRoute } from "@/routes/_app/invoices/autogiro";
import { Route as InterestRoute } from "@/routes/_app/invoices/late-payment-interest";
import { Route as SettlementsRoute } from "@/routes/_app/invoices/settlements";

/**
 * Fortknox-only cases (no Accounted test renders these invoicing.web.08 pages): what each page reads, what it offers
 * and what it sends.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const router = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  refresh: vi.fn(),
}));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));
const search = vi.hoisted(() => ({ value: "" }));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(search.value),
}));
const writer = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => writer }));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ children, ...rest }: AnchorHTMLAttributes<HTMLAnchorElement>) => (
    <a {...rest}>{children}</a>
  ),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: React.ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
  toast,
}));
const EMPTY = vi.hoisted((): never[] => []);
vi.mock("@/lib/reference-data/hooks", () => ({
  useAccounts: () => ({ accounts: EMPTY, isLoading: false, error: null }),
  useCustomers: () => ({ customers: EMPTY, isLoading: false, error: null }),
}));
const downloadFile = vi.hoisted(() =>
  vi.fn(async (_input: { url: string }) => ({ ok: true })),
);
vi.mock("@/lib/browser/download-file", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/browser/download-file")>()),
  downloadFile,
}));

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

async function open(
  Route: typeof AutogiroRoute | typeof InterestRoute | typeof SettlementsRoute,
) {
  const Page = Route.options.component;
  if (!Page) throw new Error("no component");
  await Page.preload?.();
  return render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
        <Suspense>
          <Page />
        </Suspense>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

const posts = () =>
  apiFetch.mock.calls
    .filter(([, init]) => init?.method === "POST")
    .map(([path, init]) => [
      path,
      init.body ? JSON.parse(init.body) : undefined,
    ]);

beforeEach(() => {
  apiFetch.mockReset();
  toast.mockReset();
  downloadFile.mockClear();
  router.replace.mockReset();
  writer.canWrite = true;
  search.value = "";
});
afterEach(cleanup);

describe("/invoices/autogiro", () => {
  const t = sv.autogiro;
  const due = (id: string, amount: number, blocker: string | null = null) => ({
    invoice_id: id,
    invoice_number: `F${id}`,
    customer_id: "k1",
    customer_name: "Kund AB",
    payer_number: "1001",
    mandate_id: "m1",
    due_date: "2026-12-30",
    notice_date: "2026-12-01",
    debit_date: "2026-12-30",
    amount,
    reference: "123",
    blocker,
  });
  const overview = (over: Record<string, unknown> = {}) => ({
    settings: { customer_number: "123456", bankgiro: "50501055" },
    mandates: [],
    due: [due("1", 100.1), due("2", 200.2), due("3", 50, "mandate_not_active")],
    debits: [],
    files: [],
    ...over,
  });
  const respond = (data: unknown) =>
    apiFetch.mockImplementation(
      async (_path: string, init?: { method?: string }) =>
        init?.method === "POST"
          ? json({
              data: {
                file: { id: "file-1", filename: "BFEP.txt" },
                debits: 1,
                total: 200.2,
                skipped: [],
              },
            })
          : json({ data }),
    );

  it("says the pilot is closed when the company is not in it", async () => {
    respond({
      enabled: false,
      overview: overview({ settings: null, due: [] }),
    });
    await open(AutogiroRoute);
    expect(await screen.findByText(t.pilot_title)).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledWith("/invoices/autogiro", undefined);
  });

  it("writes a file for the chosen invoices only and downloads it", async () => {
    respond({ enabled: true, overview: overview() });
    await open(AutogiroRoute);
    expect(
      await screen.findByRole("button", { name: t.create_file }),
    ).toBeTruthy();
    const row = screen.getByText("F1").closest("tr") as HTMLElement;
    fireEvent.click(within(row).getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Skapa betalfil (1)" }));
    fireEvent.click(
      await screen.findByRole("button", { name: t.create_file_confirm }),
    );
    await waitFor(() => expect(downloadFile).toHaveBeenCalledOnce());
    expect(posts()).toEqual([
      ["/invoices/autogiro/debit-files", { invoice_ids: ["2"] }],
    ]);
    expect(downloadFile.mock.calls[0]?.[0].url).toMatch(
      /\/invoices\/autogiro\/files\/file-1$/,
    );
  });

  it("offers a member who cannot write no file", async () => {
    writer.canWrite = false;
    respond({ enabled: true, overview: overview() });
    await open(AutogiroRoute);
    expect(await screen.findByText("F1")).toBeTruthy();
    expect(screen.queryByRole("button", { name: t.create_file })).toBeNull();
  });

  it("says why it could not be read, and reads again", async () => {
    apiFetch.mockImplementationOnce(async () =>
      json({ error: { code: "INTERNAL_ERROR" } }, 500),
    );
    await open(AutogiroRoute);
    expect(await screen.findByText(t.load_failed_title)).toBeTruthy();
    respond({ enabled: true, overview: overview() });
    fireEvent.click(screen.getByRole("button", { name: sv.common.retry }));
    expect(await screen.findByText("F1")).toBeTruthy();
  });
});

describe("/invoices/late-payment-interest", () => {
  const t = sv.latePaymentInterest;
  const paid = (id: string, over: Record<string, unknown> = {}) => ({
    invoice_id: id,
    invoice_number: `F${id}`,
    customer_id: "k1",
    customer_name: "Kund AB",
    currency: "SEK",
    due_date: "2026-10-01",
    paid_late_amount: 10000,
    last_payment_date: "2026-10-31",
    days_late: 30,
    interest: 82.19,
    fully_paid: true,
    interest_invoice: null,
    ...over,
  });
  const report = (over: Record<string, unknown> = {}) => ({
    as_of: "2026-12-27",
    rate: 0.1,
    rate_is_override: false,
    consumer_rate_ceiling: null,
    paid_late: [
      paid("1"),
      paid("2", { fully_paid: false }),
      paid("3", {
        interest_invoice: { id: "r1", invoice_number: "F900", status: "sent" },
      }),
    ],
    overdue_open: [],
    totals: [
      { currency: "SEK", paid_late_interest: 246.57, overdue_interest: 0 },
    ],
    ...over,
  });

  it("shows the rate and each invoice, and offers a räntefaktura for what can be charged", async () => {
    apiFetch.mockImplementation(
      async (_path: string, init?: { method?: string }) =>
        json({
          data:
            init?.method === "POST"
              ? { created: [{ invoice_id: "d1" }], failed: [] }
              : report(),
        }),
    );
    await open(InterestRoute);
    expect(await screen.findByText(/^Räntesats idag 10 % per år/)).toBeTruthy();
    expect(apiFetch).toHaveBeenCalledWith("/invoices/late-payment-interest", {
      cache: "no-store",
    });
    expect(screen.getByText(t.interest_invoice_not_fully_paid)).toBeTruthy();
    expect(screen.getByText("F900").getAttribute("href")).toBe("/invoices/r1");
    fireEvent.click(screen.getByRole("button", { name: t.create_button }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(dialog)
        .getAllByRole("button", { name: /^Skapa/ })
        .at(-1) as HTMLElement,
    );
    await waitFor(() => expect(posts()).toHaveLength(1));
    expect(posts()[0]).toEqual([
      "/invoices/late-payment-interest/invoices",
      { invoice_ids: ["1"] },
    ]);
  });

  it("offers no räntefaktura when nothing can be charged", async () => {
    apiFetch.mockImplementation(async () =>
      json({ data: report({ paid_late: [paid("2", { fully_paid: false })] }) }),
    );
    await open(InterestRoute);
    expect(await screen.findByText("F2")).toBeTruthy();
    expect(screen.queryByRole("button", { name: t.create_button })).toBeNull();
  });

  it("says so when there is no interest, and when it could not be read", async () => {
    apiFetch.mockImplementation(async () =>
      json({ data: report({ paid_late: [], totals: [] }) }),
    );
    await open(InterestRoute);
    expect(await screen.findByText(t.empty_title)).toBeTruthy();
    cleanup();
    apiFetch.mockImplementation(async () => json({}, 500));
    await open(InterestRoute);
    expect(await screen.findByText(t.load_failed)).toBeTruthy();
  });
});

describe("/invoices/settlements", () => {
  const t = sv.settlements;
  const payment = (id: string, over: Record<string, unknown> = {}) => ({
    id,
    caseId: "c1",
    invoiceId: `inv-${id}`,
    paidAt: "2026-12-01",
    capitalPaid: 1250,
    toAgency: 0,
    status: "pending",
    reviewReason: null,
    journalEntryId: null,
    settlementId: null,
    invoiceNumber: `F${id}`,
    customerName: "Kund AB",
    voucher: null,
    ...over,
  });
  const settlement = {
    id: "s1",
    providerSettlementRef: "UTB-77",
    paymentDate: "2026-12-05",
    amount: 2500,
    currency: "SEK",
    status: "received",
    needsMappingReason: null,
    journalEntryId: null,
    bankReference: null,
    acknowledged: false,
    duplicateCleared: false,
    ignoredReason: null,
    voucher: null,
  };
  const respond = (answers: Record<string, unknown> = {}) =>
    apiFetch.mockImplementation(
      async (path: string, init?: { method?: string }) =>
        init?.method === "POST"
          ? json({
              data: answers[path.split("/")[3] ?? ""] ?? {
                outcome: "booked",
                journal_entry_id: "je1",
              },
            })
          : json({
              data: {
                provider: "Acme Inkasso",
                settlements: [settlement],
                collectedPayments: [
                  payment("1"),
                  payment("2"),
                  payment("3", {
                    status: "booked",
                    journalEntryId: "je3",
                    voucher: "C12",
                  }),
                ],
              },
            }),
    );

  it("books one payment after a confirm that says what is booked, and reads the list again", async () => {
    respond();
    await open(SettlementsRoute);
    expect(
      await screen.findByText("Avräkningar från Acme Inkasso"),
    ).toBeTruthy();
    expect(screen.getByText("C12").getAttribute("href")).toBe(
      "/bookkeeping/je3",
    );
    fireEvent.click(
      screen.getAllByRole("button", { name: t.row_book })[0] as HTMLElement,
    );
    expect(
      await screen.findByText(/bokförs som betalning av faktura F1 den/),
    ).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: t.payment_book }));
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({ title: t.toast_payment_booked }),
      ),
    );
    expect(posts()).toEqual([["/collections/payments/1/book", undefined]]);
    expect(
      apiFetch.mock.calls.filter(
        ([path]) => path === "/collections/settlements",
      ),
    ).toHaveLength(2);
  });

  it("books them all and counts the ones that could not be", async () => {
    respond({ "2": { outcome: "needs_review", reason: "X" } });
    await open(SettlementsRoute);
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Bokför alla 2 inbetalningar",
      }),
    );
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Bokför alla 2 inbetalningar",
      }),
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: "En inbetalning bokförd",
        description:
          "En inbetalning kunde inte bokföras. Skälet står på raden.",
        variant: "destructive",
      }),
    );
    expect(posts().map(([path]) => path)).toEqual([
      "/collections/payments/1/book",
      "/collections/payments/2/book",
    ]);
  });

  it("opens a payout through the address, keeping the rest of it", async () => {
    search.value = "payment=1";
    respond();
    await open(SettlementsRoute);
    fireEvent.click(await screen.findByRole("button", { name: "UTB-77" }));
    expect(router.replace).toHaveBeenCalledWith(
      "/invoices/settlements?payment=1&settlement=s1",
      { scroll: false },
    );
  });

  it("reads the payout the address names", async () => {
    search.value = "settlement=s1";
    apiFetch.mockImplementation(async (path: string) =>
      path === "/collections/settlements"
        ? json({
            data: { provider: null, settlements: [], collectedPayments: [] },
          })
        : json({}, 404),
    );
    await open(SettlementsRoute);
    await waitFor(() =>
      expect(apiFetch.mock.calls.map(([path]) => path)).toContain(
        "/collections/settlements/s1",
      ),
    );
  });

  it("offers no booking to a member who cannot write", async () => {
    writer.canWrite = false;
    respond();
    await open(SettlementsRoute);
    expect(await screen.findByText("F1")).toBeTruthy();
    expect(screen.queryByRole("button", { name: t.row_book })).toBeNull();
  });
});
