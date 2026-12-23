// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { type ReactNode, useState } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import { bookingScreenHref } from "@/lib/bookkeeping/booking-screen";
import {
  type ToBookRow,
  toBookListHref,
  toBookScreenSubject,
} from "@/lib/bookkeeping/to-book";
import sv from "@/messages/sv.json";
import {
  ManualAccrualDialog,
  type ManualAccrualPrefill,
} from "./ManualAccrualDialog";
import {
  type PaymentPreviewEditor,
  PaymentPreviewLinesCard,
  usePaymentPreviewEditor,
} from "./PaymentPreviewLinesCard";
import type { PaymentPreviewLine } from "./payment-preview-lines";
import { ToBookList } from "./ToBookList";
import type { ToBookRowsRead } from "./use-to-book-rows";

/**
 * Fortknox-only cases (Accounted had no test that renders these bookkeeping.web.09 components): the door each row of
 * Att bokföra opens, what "Ny periodisering" reads and writes, and what the payment rows card hands its dialog.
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
  useCashAccounts: () => ({
    cashAccounts: [{ id: "ca1", name: "Företagskonto" }],
  }),
  useAccounts: () => ({ accounts: [], isLoading: false }),
  useFiscalPeriods: () => ({
    periods: [
      { id: "fp1", period_start: "2026-01-01", period_end: "2026-12-31" },
    ],
  }),
}));

const list = vi.hoisted(() => ({ read: {} as object }));
vi.mock("./use-to-book-rows", () => ({ useToBookRows: () => list.read }));

const dialogs = vi.hoisted(() => ({
  matcher: [] as Record<string, unknown>[],
  skattekonto: [] as Record<string, unknown>[],
}));
vi.mock("@/components/transactions/MatchVoucherDialog", () => ({
  MatchVoucherDialog: (props: Record<string, unknown>) => {
    dialogs.matcher.push(props);
    return (
      <button type="button" onClick={props.onLinked as () => void}>
        link
      </button>
    );
  },
}));
vi.mock("@/components/skattekonto/SkattekontoBookDialog", () => ({
  default: (props: Record<string, unknown>) => {
    dialogs.skattekonto.push(props);
    return (
      <button type="button" onClick={props.onBooked as () => void}>
        book
      </button>
    );
  },
}));

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

const COMPANY: CompanyContextValue = {
  company: {
    id: "c1",
    name: "Acme AB",
    entity_type: "aktiebolag",
    accounting_framework: "k2",
  } as never,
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

function show(node: ReactNode, at = "/") {
  router = createRouter({
    routeTree: createRootRoute({
      component: () => node,
      notFoundComponent: () => node,
    }),
    history: createMemoryHistory({ initialEntries: [at] }),
  }) as never;
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <QueryClientProvider client={new QueryClient()}>
        <CompanyProvider value={COMPANY}>
          <TooltipProvider>
            <RouterProvider router={router as never} />
          </TooltipProvider>
        </CompanyProvider>
      </QueryClientProvider>
    </IntlProvider>,
  );
}

beforeEach(() => {
  api.calls.length = 0;
  api.respond = () => undefined;
  dialogs.matcher.length = 0;
  dialogs.skattekonto.length = 0;
});
afterEach(cleanup);

describe("Att bokföra", () => {
  const row = (over: Partial<ToBookRow>): ToBookRow => ({
    key: over.name ?? "row",
    kind: "bank",
    transactionId: null,
    skattekontoId: null,
    inboxItemId: null,
    date: "2026-11-20",
    name: "",
    amount: -125,
    currency: "SEK",
    cashAccountId: "ca1",
    underlag: "missing",
    foundKind: null,
    suggestion: null,
    ...over,
  });
  const ROWS = [
    row({ name: "Kaffe", transactionId: "t1" }),
    row({
      name: "Kund",
      transactionId: "t2",
      amount: 500,
      suggestion: { kind: "invoice", number: "17" },
    }),
    row({
      name: "Lön",
      transactionId: "t3",
      suggestion: {
        kind: "salary",
        journalEntryId: "je3",
        period: "2026-11",
      },
    }),
    row({
      name: "Papper",
      kind: "document",
      inboxItemId: "i1",
      underlag: "document",
    }),
    row({
      name: "Skatt",
      kind: "skattekonto",
      skattekontoId: "s1",
      underlag: "skatteverket",
    }),
  ];
  const read = (over: Partial<ToBookRowsRead> = {}) => {
    const value = {
      rows: ROWS,
      skattekonto: { rows: [{ id: "s1" }] as never, account: "1630" },
      loading: false,
      failed: false,
      retry: vi.fn(async () => undefined),
      refreshBankRows: vi.fn(async () => undefined),
      refreshSkattekonto: vi.fn(async () => undefined),
      ...over,
    } as ToBookRowsRead;
    list.read = value;
    return value;
  };
  const hrefOf = async (name: string) =>
    (await screen.findByText(name)).closest("a")?.getAttribute("href");

  it("opens the booking screen, Bankrader's match or the document, with the list to come back to", async () => {
    read();
    show(<ToBookList inkorgV2Enabled />, "/att-bokfora");
    expect(await hrefOf("Kaffe")).toBe(
      bookingScreenHref(toBookScreenSubject(ROWS[0]), toBookListHref("all")),
    );
    expect(await hrefOf("Kund")).toBe(
      "/transactions?view=inbox&highlight=t2&open=match",
    );
    expect(screen.getByText("Faktura 17")).toBeTruthy();
    expect(await hrefOf("Papper")).toBe(
      `/inkorg?fokus=i1&tillbaka=${encodeURIComponent("/att-bokfora")}`,
    );
  });

  it("keeps the filter in the address and shows its rows only", async () => {
    read();
    show(<ToBookList inkorgV2Enabled={false} />, toBookListHref("no_bank"));
    expect(await hrefOf("Papper")).toBe("/e/general/invoice-inbox");
    expect(screen.queryByText("Kaffe")).toBeNull();
    fireEvent.click(screen.getByText(sv.to_book_list.filter_all));
    expect(await screen.findByText("Kaffe")).toBeTruthy();
    expect(router.history.location.href).toBe("/att-bokfora");
  });

  it("opens the matcher on the salary run's verifikat and reads the bank rows again once linked", async () => {
    const value = read();
    show(<ToBookList inkorgV2Enabled />, "/att-bokfora");
    fireEvent.click(await screen.findByText("Lön"));
    fireEvent.click(await screen.findByText("link"));
    expect(dialogs.matcher[0]).toMatchObject({
      preferredJournalEntryId: "je3",
      preferredNote: expect.stringContaining("Lönekörningen för 2026-11"),
      transaction: { id: "t3", amount: -125, cash_account_id: "ca1" },
    });
    await waitFor(() => expect(screen.queryByText("link")).toBeNull());
    expect(value.refreshBankRows).toHaveBeenCalledOnce();
  });

  it("books a skattekonto event in its dialog", async () => {
    const value = read();
    show(<ToBookList inkorgV2Enabled />, "/att-bokfora");
    fireEvent.click(await screen.findByText("Skatt"));
    fireEvent.click(await screen.findByText("book"));
    expect(dialogs.skattekonto[0]).toMatchObject({
      row: { id: "s1" },
      skattekontoAccount: "1630",
    });
    await waitFor(() => expect(screen.queryByText("book")).toBeNull());
    expect(value.refreshSkattekonto).toHaveBeenCalledOnce();
  });

  it("offers a retry when the read failed and says so when nothing waits", async () => {
    const value = read({ rows: [], failed: true });
    show(<ToBookList inkorgV2Enabled />, "/att-bokfora");
    expect(await screen.findByText(sv.to_book_list.load_error)).toBeTruthy();
    fireEvent.click(screen.getByText("Försök igen"));
    expect(value.retry).toHaveBeenCalledOnce();
    cleanup();
    read({ rows: [] });
    show(<ToBookList inkorgV2Enabled />, "/att-bokfora");
    expect(
      await screen.findByText(sv.to_book_list.empty_all_title),
    ).toBeTruthy();
  });
});

describe("Ny periodisering", () => {
  const PREFILL: ManualAccrualPrefill = {
    balance_account: "1710",
    target_account: "5010",
    description: "Hyra",
    origin_journal_entry_id: "je1",
    origin_label: "A12",
  };
  const field = (label: string) =>
    screen.getByLabelText(label) as HTMLInputElement;
  const type = (label: string, value: string) =>
    fireEvent.change(field(label), { target: { value } });
  const BODY = {
    direction: "expense",
    amount_sek: 1200.5,
    balance_account: "1710",
    target_account: "5010",
    period_start: "2026-11-01",
    months: 2,
    description: "Hyra",
    origin_journal_entry_id: "je1",
  };

  it("prefills what remains on the account, previews with a dry run and creates the same plan", async () => {
    api.respond = (method, path) =>
      method === "GET"
        ? json({ data: { deferral: true, available_sek: 1200.5 } })
        : path === "/bookkeeping/accruals"
          ? json({
              data: {
                installments: [
                  { period_month: "2026-11-01", amount: 600.25 },
                  { period_month: "2026-12-01", amount: 600.25 },
                ],
              },
            })
          : undefined;
    const onCreated = vi.fn();
    show(
      <ManualAccrualDialog
        open
        onOpenChange={() => {}}
        onCreated={onCreated}
        prefill={PREFILL}
      />,
    );
    expect(await screen.findByText("Utgår från verifikat A12.")).toBeTruthy();
    await waitFor(() =>
      expect(field(sv.accruals.manual_amount).value).toBe("1200,50"),
    );
    expect(api.calls[0].path).toBe(
      "/bookkeeping/accruals/available?direction=expense&balance_account=1710&origin_journal_entry_id=je1",
    );
    // Under K2's limit for the year: advice, never a block.
    type(sv.accruals.manual_period_start, "2026-11-01");
    type(sv.accruals.manual_months, "2");
    expect(await screen.findByText(/7.000 kr/)).toBeTruthy();
    fireEvent.click(screen.getByText(sv.accruals.manual_preview));
    expect(await screen.findByText("2026-12")).toBeTruthy();
    fireEvent.click(screen.getByText(sv.accruals.manual_confirm));
    await waitFor(() => expect(onCreated).toHaveBeenCalledOnce());
    expect(
      api.calls.filter((c) => c.method === "POST").map((c) => c.body),
    ).toEqual([
      { ...BODY, dry_run: true },
      { ...BODY, dry_run: false },
    ]);
  });

  it("keeps a typed amount when the room is read again, and drops the preview on an edit", async () => {
    api.respond = (method) =>
      method === "GET"
        ? json({ data: { deferral: true, available_sek: 900 } })
        : json({
            data: {
              installments: [{ period_month: "2026-11-01", amount: 300 }],
            },
          });
    show(
      <ManualAccrualDialog
        open
        onOpenChange={() => {}}
        onCreated={() => {}}
        prefill={PREFILL}
      />,
    );
    await screen.findByText("Utgår från verifikat A12.");
    type(sv.accruals.manual_amount, "300");
    type(sv.accruals.manual_period_start, "2026-11-01");
    expect(
      await screen.findByText(/Kvar att periodisera på 1710/),
    ).toBeTruthy();
    expect(field(sv.accruals.manual_amount).value).toBe("300");
    fireEvent.click(screen.getByText(sv.accruals.manual_preview));
    expect(await screen.findByText("2026-11")).toBeTruthy();
    type(sv.accruals.manual_months, "3");
    expect(screen.queryByText("2026-11")).toBeNull();
    expect(
      (
        screen
          .getByText(sv.accruals.manual_confirm)
          .closest("button") as HTMLButtonElement
      ).disabled,
    ).toBe(true);
  });

  it("shows why the room could not be read", async () => {
    api.respond = () =>
      json({ error: { code: "X", message: "Kontot saknar saldo." } }, 400);
    show(
      <ManualAccrualDialog
        open
        onOpenChange={() => {}}
        onCreated={() => {}}
        prefill={PREFILL}
      />,
    );
    expect(await screen.findByText("Kontot saknar saldo.")).toBeTruthy();
  });
});

describe("the payment dialogs' Bokföring card", () => {
  const LINES: PaymentPreviewLine[] = [
    {
      account_number: "2440",
      debit_amount: 100,
      credit_amount: 0,
      description: "Skuld",
      dimensions: { "1": "P10" },
    },
    {
      account_number: "1930",
      debit_amount: 0,
      credit_amount: 100,
      description: "Bank",
    },
  ];
  let editor: PaymentPreviewEditor;
  function Card({ lines = LINES }: { lines?: PaymentPreviewLine[] }) {
    editor = usePaymentPreviewEditor(lines, { "2": "K1" });
    return <PaymentPreviewLinesCard editor={editor} lines={lines} canEdit />;
  }
  const words = sv.tx_invoice_match;
  const done = () =>
    screen
      .getByText(words.booking_done_editing)
      .closest("button") as HTMLButtonElement;

  it("books the route's default until edited, then the user's rows, which Klart keeps", async () => {
    show(<Card />);
    fireEvent.click(await screen.findByText(words.booking_edit));
    fireEvent.change(screen.getByDisplayValue("Skuld"), {
      target: { value: "Delbetalning" },
    });
    fireEvent.click(done());
    expect(await screen.findByText("Delbetalning")).toBeTruthy();
    expect(editor.isEditing).toBe(false);
    expect(editor.payload).toEqual([
      {
        account_number: "2440",
        debit_amount: 100,
        credit_amount: 0,
        line_description: "Delbetalning",
        dimensions: { "1": "P10" },
      },
      {
        account_number: "1930",
        debit_amount: 0,
        credit_amount: 100,
        line_description: "Bank",
      },
    ]);
  });

  it("holds Klart and the payload while the rows do not balance, and Återställ brings the preview back", async () => {
    show(<Card />);
    expect((await screen.findByText(words.booking_title)).tagName).toBe("P");
    expect(editor.payload).toBeUndefined();
    fireEvent.click(screen.getByText(words.booking_edit));
    fireEvent.change(screen.getAllByDisplayValue("100")[0], {
      target: { value: "90,50" },
    });
    expect(screen.getByText(/9,50/)).toBeTruthy();
    expect(done().disabled).toBe(true);
    expect(editor.payload).toBeUndefined();
    fireEvent.click(screen.getByText(words.booking_add_line));
    expect(editor.lines[2]).toMatchObject({
      side: "debit",
      dimensions: { "2": "K1" },
    });
    expect(screen.getByText(words.booking_account_invalid)).toBeTruthy();
    fireEvent.click(screen.getByText(words.booking_reset));
    expect(editor.lines).toHaveLength(2);
    expect(done().disabled).toBe(false);
  });

  it("keeps the user's rows when the preview is read again", async () => {
    function Dialog() {
      const [lines, setLines] = useState(LINES);
      return (
        <>
          <button
            type="button"
            onClick={() =>
              setLines(LINES.map((l) => ({ ...l, description: "Ny" })))
            }
          >
            refetch
          </button>
          <Card lines={lines} />
        </>
      );
    }
    show(<Dialog />);
    fireEvent.click(await screen.findByText("refetch"));
    expect(await screen.findAllByText("Ny")).toHaveLength(2);
    fireEvent.click(screen.getByText(words.booking_edit));
    fireEvent.click(screen.getAllByText(words.booking_credit)[0]);
    fireEvent.click(screen.getAllByText(words.booking_debit)[1]);
    fireEvent.click(done());
    fireEvent.click(screen.getByText("refetch"));
    expect(editor.payload?.map((l) => l.credit_amount)).toEqual([100, 0]);
  });
});
