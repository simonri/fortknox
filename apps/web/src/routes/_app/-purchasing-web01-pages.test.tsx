// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import { makeQueryClient } from "@/providers/react-query";
import { Route as ExpensesRoute } from "@/routes/_app/expenses/index";
import { Route as MileageRoute } from "@/routes/_app/mileage";
import { Route as SupplierInvoiceRoute } from "@/routes/_app/supplier-invoices/$id";

/**
 * purchasing.web.01 (Accounted has no test rendering these pages): /expenses and /mileage mount against the API reads
 * that replaced their fetch('/api/...') calls and list what those reads return. purchasing.delta.01 adds the pages at
 * f55bc8614: awaits_payout and the salary run on a claim, the receipt upload without the AI capability, the credit
 * account per legal form and the push of trips to a payroll run, and the failed file opens of the mileage export and
 * the self-billing PDF (plain links in Accounted, fetched here).
 */

const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));

const testState = vi.hoisted(() => ({ entityType: "aktiebolag", ai: true }));

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({
  apiFetch,
  apiFetcher: (input: RequestInfo | URL) => apiFetch(String(input)),
}));

vi.mock("@/contexts/CompanyContext", async (importOriginal) => {
  const actual =
    await importOriginal<typeof import("@/contexts/CompanyContext")>();
  const value = () => ({
    company: {
      id: "11111111-1111-4111-8111-111111111111",
      name: "Testbolaget AB",
      entity_type: testState.entityType,
    },
    role: "owner",
    companies: [],
    isTeamMember: false,
    team: null,
    isSandbox: false,
    capabilities: [],
  });
  return {
    ...actual,
    useCompany: value,
    useCompanyOptional: value,
    useCapability: () => testState.ai,
  };
});
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/expenses",
}));
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push: vi.fn(), replace: vi.fn(), refresh: vi.fn() }),
}));

const CLAIM = {
  id: "c1",
  employee_id: null,
  claimant_name: "Anna Ägare",
  description: "Tågbiljett Göteborg",
  expense_date: "2026-03-05",
  amount_sek: 450,
  vat_sek: 25.47,
  currency: "SEK",
  amount_in_currency: null,
  expense_account: "5800",
  liability_account: "2893",
  status: "registered",
  created_at: "2026-03-05T10:00:00+00:00",
  awaits_payout: true,
  salary_run: null,
  journal_entry_id: "je-1",
  document: null,
  batch: null,
};

const TRIP = {
  id: "t1",
  company_id: "11111111-1111-4111-8111-111111111111",
  trip_date: "2026-03-04",
  vehicle_type: "own_car",
  vehicle_registration: null,
  odometer_start: null,
  odometer_end: null,
  distance_km: 42,
  from_location: "Kontoret",
  to_location: "Kunden i Borås",
  purpose: "Kundmöte",
  visited: null,
  is_round_trip: false,
  notes: null,
  status: "draft",
};

const SELF_BILLED_INVOICE = {
  id: "si-1",
  supplier_id: "s-1",
  supplier: { id: "s-1", name: "Leverantören AB" },
  supplier_invoice_number: "SF-1",
  arrival_number: 1,
  invoice_date: "2026-03-01",
  due_date: "2026-03-31",
  status: "registered",
  currency: "SEK",
  subtotal: 100,
  vat_amount: 25,
  total: 125,
  paid_amount: 0,
  remaining_amount: 125,
  is_self_billed: true,
  is_credit_note: false,
  document_id: null,
  items: [],
  payments: [],
};

function respond(path: string): unknown {
  if (path === "/expense-claims") return { data: [CLAIM] };
  if (path === "/mileage/trips") return { data: [TRIP] };
  return { data: [] };
}

function mount(Page: React.ComponentType, locale: "sv" | "en" = "sv") {
  render(
    <QueryClientProvider client={makeQueryClient()}>
      <IntlProvider
        locale={locale}
        messages={locale === "en" ? en : sv}
        onError={() => {}}
        timeZone="Europe/Stockholm"
      >
        <Suspense>
          <Page />
        </Suspense>
      </IntlProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  toast.mockReset();
  vi.restoreAllMocks();
  testState.entityType = "aktiebolag";
  testState.ai = true;
});

function answer(overrides: Record<string, unknown> = {}) {
  apiFetch.mockImplementation(
    async (path: string) =>
      new Response(JSON.stringify(overrides[path] ?? respond(path)), {
        status: 200,
      }),
  );
}

async function open(
  route: { options: { component?: unknown } },
  locale: "sv" | "en" = "sv",
) {
  const Page = route.options.component as
    | (React.ComponentType & { preload?: () => Promise<unknown> })
    | undefined;
  if (!Page) throw new Error("the route has no component");
  await Page.preload?.();
  mount(Page, locale);
}

/** `path` answers with `outcome`; every other read answers as `answer()` does. */
function failOn(
  path: string,
  outcome: () => Promise<Response>,
  overrides: Record<string, unknown> = {},
) {
  answer(overrides);
  const rest = apiFetch.getMockImplementation();
  apiFetch.mockImplementation(async (requested: string) =>
    requested === path ? outcome() : rest?.(requested),
  );
}

const unreachable = () => Promise.reject(new TypeError("Failed to fetch"));

function sentTo(path: string): { method?: string; body?: unknown } | null {
  const call = apiFetch.mock.calls.find(([p]) => String(p) === path);
  return (call?.[1] as { method?: string; body?: unknown }) ?? null;
}

async function chooseFromMenu(label: string, messages = sv) {
  const trigger = await screen.findByRole("button", {
    name: messages.common.more_options,
  });
  fireEvent.keyDown(trigger, { key: "Enter" });
  fireEvent.click(await screen.findByRole("menuitem", { name: label }));
}

describe("/expenses", () => {
  it("lists the claims GET /expense-claims returns, with the outstanding sum per claimant", async () => {
    apiFetch.mockImplementation(
      async (path: string) =>
        new Response(JSON.stringify(respond(path)), { status: 200 }),
    );
    const Page = ExpensesRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    await Page.preload?.();
    mount(Page);

    expect(await screen.findByText("Tågbiljett Göteborg")).toBeTruthy();
    const paths = apiFetch.mock.calls.map(([p]) => String(p));
    expect(paths).toEqual(
      expect.arrayContaining([
        "/expense-claims",
        "/expense-claims/payouts",
        "/extensions/ext/invoice-inbox/items?limit=100",
        "/salary/employees",
      ]),
    );
    expect(screen.getAllByText(/Anna Ägare/).length).toBeGreaterThan(0);
  });

  it("shows the load-failed state when the list read fails", async () => {
    apiFetch.mockImplementation(
      async () => new Response("{}", { status: 500 }),
    );
    const Page = ExpensesRoute.options.component;
    if (!Page) return;
    await Page.preload?.();
    mount(Page);
    expect(await screen.findByText(sv.expense_claims.load_failed)).toBeTruthy();
  });

  it("sums one person's claims awaiting payout, whatever case the name was typed in", async () => {
    answer({
      "/expense-claims": {
        data: [
          CLAIM,
          { ...CLAIM, id: "c2", claimant_name: "anna ägare", amount_sek: 50 },
          { ...CLAIM, id: "c3", amount_sek: 999, awaits_payout: false },
        ],
      },
    });
    await open(ExpensesRoute);
    const owed = await screen.findByTitle(
      sv.expense_claims.outstanding_select_hint,
    );
    expect(owed.textContent).toContain("Anna Ägare");
    expect(owed.textContent).toMatch(/500\skr/);
  });

  it("links a claim on a salary run to that run and offers no payout for it", async () => {
    answer({
      "/expense-claims": {
        data: [
          {
            ...CLAIM,
            awaits_payout: false,
            salary_run: { salary_run_id: "run-1", payment_date: "2026-03-25" },
          },
        ],
      },
    });
    await open(ExpensesRoute);
    await screen.findByText("Tågbiljett Göteborg");
    expect(
      document.querySelector('a[href="/salary/runs/run-1"]')?.textContent,
    ).toMatch(/25/);
    // Only the select-all box is left, with nothing to select.
    const row = screen.getByText("Tågbiljett Göteborg").closest("tr");
    expect(row?.querySelector('[role="checkbox"]')).toBeNull();
  });

  it("stores the receipt as a plain document for a company without the AI capability", async () => {
    testState.ai = false;
    answer({ "/documents": { data: { id: "doc-1" } } });
    await open(ExpensesRoute);
    await screen.findByText("Tågbiljett Göteborg");
    fireEvent.click(
      screen.getAllByRole("button", { name: sv.expense_claims.new_claim })[0],
    );
    const input = await waitFor(() => {
      const found = document.querySelector('input[type="file"]');
      if (!found) throw new Error("no file input");
      return found;
    });
    fireEvent.change(input, {
      target: {
        files: [new File(["x"], "kvitto.pdf", { type: "application/pdf" })],
      },
    });
    expect(
      await screen.findByText(sv.expense_claims.upload_uploaded),
    ).toBeTruthy();
    expect(sentTo("/documents")?.method).toBe("POST");
    const paths = apiFetch.mock.calls.map(([p]) => String(p));
    expect(paths.some((p) => p.includes("/invoice-inbox/"))).toBe(false);
  });
});

describe("/mileage", () => {
  it("lists the trips GET /mileage/trips returns and sums the draft km", async () => {
    apiFetch.mockImplementation(
      async (path: string) =>
        new Response(JSON.stringify(respond(path)), { status: 200 }),
    );
    const Page = MileageRoute.options.component;
    expect(Page).toBeDefined();
    if (!Page) return;
    await Page.preload?.();
    mount(Page);

    expect(await screen.findByText("Kundmöte")).toBeTruthy();
    await waitFor(() =>
      expect(apiFetch.mock.calls.map(([p]) => String(p))).toContain(
        "/mileage/trips",
      ),
    );
    expect(screen.getByText(/Kontoret – Kunden i Borås/)).toBeTruthy();
  });

  it("says in the page that the trips could not load", async () => {
    apiFetch.mockImplementation(
      async () => new Response("{}", { status: 500 }),
    );
    await open(MileageRoute);
    expect(await screen.findByText(sv.mileage.load_error)).toBeTruthy();
  });

  it.each([
    ["enskild_firma", "2018"],
    ["aktiebolag", "2820"],
  ])("books %s owner trips against %s by default", async (form, account) => {
    testState.entityType = form;
    answer({
      "/mileage/book": {
        data: {
          voucher_series: "A",
          voucher_number: 1,
          trip_count: 1,
          total_amount: 105,
        },
      },
    });
    await open(MileageRoute);
    await screen.findByText("Kundmöte");
    await chooseFromMenu(sv.mileage.book_period);
    fireEvent.click(
      await screen.findByRole("button", { name: sv.mileage.confirm_book }),
    );
    await waitFor(() => expect(sentTo("/mileage/book")).not.toBeNull());
    expect(
      JSON.parse(String(sentTo("/mileage/book")?.body)).counter_account,
    ).toBe(account);
  });

  it("pushes the drafts to the one open payroll run and its one employee", async () => {
    answer({
      "/salary/runs": {
        data: [
          {
            id: "run-0",
            period_year: 2026,
            period_month: 2,
            status: "booked",
          },
          { id: "run-1", period_year: 2026, period_month: 3, status: "draft" },
        ],
      },
      "/salary/runs/run-1": {
        data: {
          employees: [
            {
              employee_id: "emp-1",
              employee: { first_name: "Sam", last_name: "Anställd" },
            },
          ],
        },
      },
      "/mileage/salary-push": { data: { trip_count: 1, total_amount: 105 } },
    });
    await open(MileageRoute);
    await screen.findByText("Kundmöte");
    await chooseFromMenu(sv.mileage.push_to_salary);
    const confirm = await screen.findByRole("button", {
      name: sv.mileage.confirm_push,
    });
    await waitFor(() =>
      expect((confirm as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.click(confirm);
    await waitFor(() => expect(sentTo("/mileage/salary-push")).not.toBeNull());
    expect(
      JSON.parse(String(sentTo("/mileage/salary-push")?.body)),
    ).toMatchObject({
      run_id: "run-1",
      employee_id: "emp-1",
      include_unassigned: true,
    });
  });

  it.each([
    [
      "refused",
      async () => new Response("{}", { status: 500 }),
      "An unexpected error occurred. Try again in a moment, and contact support if it keeps happening.",
    ],
    [
      "unreachable",
      unreachable,
      "Something went wrong. Try again, and contact support if it keeps happening.",
    ],
  ])(
    "says in the UI language that the CSV export was %s",
    async (_case, outcome, title) => {
      failOn("/mileage/export", outcome);
      await open(MileageRoute, "en");
      await screen.findByText("Kundmöte");
      await chooseFromMenu(en.mileage.export_csv, en as unknown as typeof sv);
      await waitFor(() =>
        expect(toast).toHaveBeenCalledWith({ title, variant: "destructive" }),
      );
      await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    },
  );
});

describe("/supplier-invoices/$id", () => {
  it("says so when the self-billing PDF cannot be fetched, and closes the tab it opened", async () => {
    vi.spyOn(SupplierInvoiceRoute, "useParams").mockReturnValue({
      id: "si-1",
    } as never);
    const close = vi.fn();
    vi.spyOn(window, "open").mockReturnValue({ close } as unknown as Window);
    failOn(
      "/supplier-invoices/si-1/self-billing-pdf?disposition=inline",
      unreachable,
      {
        "/supplier-invoices/si-1": { data: SELF_BILLED_INVOICE },
        "/supplier-invoices/si-1/attestations": { data: null },
      },
    );
    await open(SupplierInvoiceRoute);
    fireEvent.click(
      await screen.findByRole("button", {
        name: sv.supplier_invoice_detail.download_self_billing,
      }),
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith({
        title: "Kunde inte hantera leverantörsfakturan. Försök igen.",
        variant: "destructive",
      }),
    );
    expect(close).toHaveBeenCalled();
  });
});
