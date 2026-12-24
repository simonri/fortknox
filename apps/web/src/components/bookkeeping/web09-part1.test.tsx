// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ComponentType, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import { bookingScreenHref } from "@/lib/bookkeeping/booking-screen";
import sv from "@/messages/sv.json";
import { Route as BokforRoute } from "@/routes/_app/bokfor";
import type { Transaction } from "@/types";
import { AccrualLineInfo, useInvoiceAccrualSchedules } from "./AccrualLineInfo";
import { canReplanSchedule } from "./AccrualReplanDialog";
import BookingWhy from "./BookingWhy";
import { useToBookRows } from "./use-to-book-rows";

/**
 * Fortknox-only cases (Accounted had no test that renders these bookkeeping.web.09 components): the reads and writes
 * each makes against the API, the booking screen's route, and its step to the next row.
 */

const api = vi.hoisted(() => ({
  calls: [] as { method: string; path: string; body: unknown }[],
  respond: (_method: string, _path: string): Response | undefined => undefined,
}));

vi.mock("@/lib/extensions/api-fetch", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  apiFetch: async (
    path: string,
    init: { method?: string; body?: string } = {},
  ) => {
    const method = init.method ?? "GET";
    api.calls.push({
      method,
      path,
      body: init.body ? JSON.parse(init.body) : undefined,
    });
    return (
      api.respond(method, path) ??
      new Response(JSON.stringify({ error: "not served" }), { status: 404 })
    );
  },
}));

vi.mock("@/lib/reference-data/hooks", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  useCashAccounts: () => ({ cashAccounts: [], isLoading: false }),
}));

// The kontering form has its own suites; the screen is judged by what it hands it.
const forms = vi.hoisted(() => [] as Record<string, unknown>[]);
vi.mock("./JournalEntryForm", () => ({
  default: (props: Record<string, unknown>) => {
    forms.push(props);
    return (
      <button
        type="button"
        onClick={() => (props.onEntryCreated as (id: string) => void)("je-new")}
      >
        form
      </button>
    );
  },
}));

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

const COMPANY: CompanyContextValue = {
  company: { id: "c1", name: "Acme AB", entity_type: "aktiebolag" },
  role: "owner",
  companies: [],
  isTeamMember: false,
  team: null,
  isSandbox: false,
  capabilities: [],
  assistantAvailable: true,
  trialEndsAt: null,
  entitlementState: "paid",
  trialExpiredAt: null,
  bookingScreen: true,
};

let router: ReturnType<typeof createRouter>;
const visited: string[] = [];

function show(
  node: ReactNode,
  {
    at = "/",
    bookingScreen = true,
  }: { at?: string; bookingScreen?: boolean } = {},
) {
  router = createRouter({
    routeTree: createRootRoute({
      component: () => node,
      notFoundComponent: () => <p>not found</p>,
    }),
    history: createMemoryHistory({ initialEntries: [at] }),
  }) as never;
  // The root renders the page at every address, so where it went is the list of addresses, not the last one.
  visited.length = 0;
  router.history.subscribe(({ location }) => visited.push(location.href));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <QueryClientProvider client={client}>
        <CompanyProvider value={{ ...COMPANY, bookingScreen }}>
          <RouterProvider router={router as never} />
        </CompanyProvider>
      </QueryClientProvider>
    </IntlProvider>,
  );
}

const TX = "11111111-1111-4111-8111-111111111111";
const TX2 = "22222222-2222-4222-8222-222222222222";
const ITEM = "33333333-3333-4333-8333-333333333333";

const row = (id: string, columns: Partial<Transaction> = {}) =>
  ({
    id,
    date: "2026-11-20",
    description: `Rad ${id.slice(0, 1)}`,
    amount: -125,
    amount_sek: null,
    currency: "SEK",
    exchange_rate: null,
    cash_account_id: null,
    journal_entry_id: null,
    document_id: null,
    ...columns,
  }) as unknown as Transaction;

beforeEach(() => {
  api.calls.length = 0;
  forms.length = 0;
  api.respond = () => undefined;
});
afterEach(cleanup);

describe("BookingWhy", () => {
  const entry = {
    status: "posted",
    commit_method: "manual",
    committed_at: "2026-11-20T10:00:00+00:00",
    committed_actor_type: "user",
    committed_actor_label: null,
    user_id: "u1",
    committed_by: "u1",
  };

  it("reads the verifikat's receipts and says who booked it", async () => {
    api.respond = () =>
      json({
        data: {
          entry,
          decisions: null,
          rule: null,
          same_request: null,
          people: { u1: { name: "Anna Ek", is_you: false } },
          names: { u1: "Anna Ek" },
        },
      });
    show(<BookingWhy journalEntryId="je1" />);
    expect(await screen.findByText(sv.booking_why.title)).toBeTruthy();
    expect(api.calls[0].path).toBe(
      "/bookkeeping/journal-entries/je1/decision-receipts",
    );
    fireEvent.click(await screen.findByText(sv.booking_why.show_details));
    expect(await screen.findByText(sv.booking_why.row_decision)).toBeTruthy();
  });

  it("renders nothing when the read fails", async () => {
    show(<BookingWhy journalEntryId="je1" />);
    await waitFor(() =>
      expect(screen.queryByText(sv.booking_why.title)).toBeNull(),
    );
    expect(api.calls).toHaveLength(1);
  });
});

describe("Ändra periodisering", () => {
  const schedule = {
    id: "s1",
    status: "active",
    direction: "expense",
    balance_account: "1790",
    description: "Försäkring",
    period_start: "2026-09-01",
    period_end: "2027-03-31",
    release_day: null,
    supplier_invoice_item_id: "item1",
    invoice_item_id: null,
    installments: [{ status: "posted" }, { status: "pending" }],
  } as const;

  it("is offered for an active deferral with a month left to book", () => {
    const s = schedule as never as Parameters<typeof canReplanSchedule>[0];
    const but = (over: object) =>
      canReplanSchedule({ ...schedule, ...over } as never);
    expect(canReplanSchedule(s)).toBe(true);
    expect(canReplanSchedule(null)).toBe(false);
    expect(but({ status: "cancelled" })).toBe(false);
    expect(but({ balance_account: "2990" })).toBe(false);
    expect(but({ installments: [{ status: "posted" }] })).toBe(false);
  });

  it("previews with a dry run and commits the same change", async () => {
    const month = (period_month: string) => ({
      period_month,
      booking_date: period_month,
      amount: 100,
    });
    api.respond = (method) =>
      method === "GET"
        ? json({ data: [schedule] })
        : json({
            data: {
              remaining_amount: 100,
              before: [month("2026-10-01")],
              after: [month("2026-11-01")],
              posted_now: 0,
            },
          });
    function Page() {
      const accruals = useInvoiceAccrualSchedules(
        { supplierInvoiceId: "si1" },
        true,
      );
      return (
        <>
          <AccrualLineInfo
            start="2026-09-01"
            end="2026-12-31"
            schedule={accruals.scheduleForItem("item1")}
            canWrite
            onReplan={accruals.openReplan}
          />
          {accruals.replanDialog}
        </>
      );
    }
    show(<Page />);
    fireEvent.click(await screen.findByText(/Ändra periodisering/));
    expect(api.calls[0].path).toBe(
      "/bookkeeping/accruals?status=all&supplier_invoice_id=si1",
    );
    fireEvent.change(await screen.findByLabelText(sv.accruals.end_label), {
      target: { value: "2027-05-31" },
    });
    expect(await screen.findByText("2026-11")).toBeTruthy();
    fireEvent.click(screen.getByText(sv.accruals.replan_confirm));
    await waitFor(() =>
      expect(api.calls.filter((c) => c.method === "PATCH")).toEqual([
        {
          method: "PATCH",
          path: "/bookkeeping/accruals/s1",
          body: { period_end: "2027-05-31", dry_run: true },
        },
        {
          method: "PATCH",
          path: "/bookkeeping/accruals/s1",
          body: { period_end: "2027-05-31" },
        },
      ]),
    );
  });
});

describe("Att bokföra's rows", () => {
  function Rows() {
    const read = useToBookRows();
    return (
      <p>
        {read.loading
          ? "loading"
          : `${read.failed ? "failed" : "read"}: ${read.rows.map((r) => r.name).join(", ")}`}
      </p>
    );
  }

  it("lists the open bank rows of a company without the inbox and the skattekonto", async () => {
    api.respond = (_m, path) =>
      path.startsWith("/transactions?")
        ? json({ data: [row(TX), row(TX2)], next_cursor: null })
        : undefined;
    show(<Rows />);
    expect(await screen.findByText("read: Rad 1, Rad 2")).toBeTruthy();
    expect(api.calls[0].path).toBe("/transactions?unmatched=true");
  });

  it("suggests the booked salary run a row pays out, for a row with a cash account", async () => {
    const payout = {
      journal_entry_id: "je-l12",
      salary_run_id: "run-1",
      voucher: "L12",
      entry_date: "2026-11-25",
      period: "2026-11",
    };
    api.respond = (_m, path) => {
      if (path.startsWith("/transactions?"))
        return json({
          data: [row(TX, { cash_account_id: "ca-1930" }), row(TX2)],
          next_cursor: null,
        });
      if (path === "/transactions/salary-run-payouts")
        return json({ data: { [TX]: payout, [TX2]: payout } });
      return undefined;
    };
    function Suggestions() {
      const { rows } = useToBookRows();
      return <p>{JSON.stringify(rows.map((r) => r.suggestion))}</p>;
    }
    show(<Suggestions />);
    expect(
      await screen.findByText(
        JSON.stringify([
          { kind: "salary", journalEntryId: "je-l12", period: "2026-11" },
          null,
        ]),
      ),
    ).toBeTruthy();
    expect(
      api.calls.find((c) => c.path === "/transactions/salary-run-payouts"),
    ).toEqual({
      method: "POST",
      path: "/transactions/salary-run-payouts",
      body: { transaction_ids: [TX, TX2] },
    });
  });

  it("says when a read failed", async () => {
    api.respond = () => json({}, 500);
    show(<Rows />);
    expect(await screen.findByText("failed:")).toBeTruthy();
  });
});

describe("/bokfor", () => {
  const Page = BokforRoute.options.component as ComponentType;
  const screenAt = (id: string, found?: string) =>
    bookingScreenHref(
      {
        kind: "transaction",
        transactionId: id,
        account: null,
        foundItemId: found,
      } as never,
      "/att-bokfora",
    );

  it("goes to the doors it stands in for outside the rollout", async () => {
    show(<Page />, { at: `/bokfor?transaktion=${TX}`, bookingScreen: false });
    // The file's first render of the route: under a loaded run it takes longer than waitFor's second.
    await waitFor(() => expect(visited).toContain("/transactions"), {
      timeout: 5000,
    });
    cleanup();
    show(<Page />, { at: "/bokfor", bookingScreen: false });
    await waitFor(() => expect(visited).toContain("/bookkeeping?new"));
    expect(api.calls).toEqual([]);
  });

  it("is not found for a row the company does not have", async () => {
    show(<Page />, { at: `/bokfor?transaktion=${TX}` });
    expect(await screen.findByText("not found")).toBeTruthy();
  });

  it("opens the row with its bank leg, says a failed receipt, and Bokför opens the next row of the list", async () => {
    api.respond = (_m, path) => {
      if (path.startsWith("/bookkeeping/booking-screen"))
        return json({
          data: {
            transaction: row(path.includes(TX) ? TX : TX2),
            found: null,
            found_failed: path.includes("underlag="),
          },
        });
      if (path.startsWith("/transactions?"))
        return json({ data: [row(TX), row(TX2)], next_cursor: null });
      return undefined;
    };
    show(<Page />, { at: screenAt(TX, ITEM) });
    expect(
      await screen.findByText(sv.booking_screen.underlag_found_failed),
    ).toBeTruthy();
    expect(api.calls.map((c) => c.path)).toContain(
      `/bookkeeping/booking-screen?transaktion=${TX}&underlag=${ITEM}`,
    );
    expect(await screen.findByText(/^1 /)).toBeTruthy();
    const form = forms.at(-1) as {
      submitUrl: string;
      initialLines: Record<string, string>[];
    };
    expect(form.submitUrl).toBe(`/transactions/${TX}/book`);
    expect(
      form.initialLines.map((l) => [l.debit_amount, l.credit_amount]),
    ).toEqual([
      ["", "125.00"],
      ["125.00", ""],
    ]);
    await act(async () => {
      fireEvent.click(screen.getByText("form"));
    });
    await waitFor(() => expect(visited).toContain(screenAt(TX2)));
  });
});
