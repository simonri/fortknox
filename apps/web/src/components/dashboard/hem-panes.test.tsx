// @vitest-environment jsdom
// Hem's panes: the first items of a Börja step, Gjort's log, the first thing of a new company and its question walk.
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ComponentProps, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type CompanyContextValue,
  CompanyProvider,
} from "@/contexts/CompanyContext";
import type { WalkQuestion } from "@/lib/onboarding/question-first";
import sv from "@/messages/sv.json";
import { HemDone } from "./HemDone";
import { HemFirstThing } from "./HemFirstThing";
import { HemQuestionFirst } from "./HemQuestionFirst";
import { StepSummarySink } from "./need-count";
import { StepItems, type StepItemsKind } from "./StepItems";

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  refresh: vi.fn(),
  saveUiState: vi.fn(),
  openAi: vi.fn(),
  bank: { status: "unavailable" },
}));
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: mocks.apiFetch }));
vi.mock("@/lib/navigation/app-router", () => {
  const router = { refresh: mocks.refresh };
  return { useAppRouter: () => router };
});
vi.mock("@/lib/ui-state/client", () => ({ saveUiState: mocks.saveUiState }));
vi.mock("@/lib/onboarding/ai-clients", async (original) => ({
  ...(await original<typeof import("@/lib/onboarding/ai-clients")>()),
  openAiConnector: mocks.openAi,
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({
    href,
    children,
    ...rest
  }: {
    href: string;
    children: ReactNode;
  }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));
vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("@/components/bank-feed/use-open-payments-availability", () => ({
  useOpenPaymentsAvailability: () => mocks.bank,
}));
vi.mock("@/components/bank-feed/BankConnectDialog", () => ({
  BankConnectDialog: ({
    flow,
    onConnected,
  }: {
    flow: { close: () => void };
    onConnected: () => void;
  }) => (
    <div role="dialog">
      <button type="button" onClick={onConnected}>
        connected
      </button>
      <button type="button" onClick={flow.close}>
        close
      </button>
    </div>
  ),
}));

function show(node: ReactNode, company: { id: string } | null = { id: "c1" }) {
  const value = {
    company,
    role: "owner",
    companies: [],
    bookingScreen: false,
  } as unknown as CompanyContextValue;
  return render(
    <IntlProvider
      locale="sv"
      messages={sv}
      timeZone="Europe/Stockholm"
      onError={(error) => {
        throw error;
      }}
    >
      <CompanyProvider value={value}>{node}</CompanyProvider>
    </IntlProvider>,
  );
}
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const paths = () => mocks.apiFetch.mock.calls.map(([path]) => path);
const press = (name: string) =>
  fireEvent.click(screen.getByRole("button", { name }));

beforeEach(() => {
  mocks.bank.status = "unavailable";
  window.history.replaceState(null, "", "/?vy=borja&steg=bank");
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.resetAllMocks();
});

describe("StepItems", () => {
  const list = async (
    kind: StepItemsKind,
    data: unknown,
    href = "/dit",
  ): Promise<string[][]> => {
    mocks.apiFetch.mockResolvedValue(json({ data }));
    show(<StepItems kind={kind} total={1} href={href} />);
    const table = await screen.findByRole("table");
    return within(table)
      .getAllByRole("row")
      .slice(1)
      .map((row) => [
        within(row).getByRole("link").getAttribute("href") ?? "",
        ...within(row)
          .getAllByRole("cell")
          .map((cell) => (cell.textContent ?? "").replace(/\s/g, " ").trim()),
      ]);
  };
  const invoice = { invoice_number: "F1", customer: { name: "Acme AB" } };

  it.each<[StepItemsKind, Record<string, unknown>, string[]]>([
    [
      "overdue",
      {
        ...invoice,
        due_date: "2026-02-01",
        remaining_amount: null,
        total: 100.5,
        currency: "SEK",
      },
      ["/invoices/r1", "Acme AB · F1", "2026-02-01", "100,50"],
    ],
    [
      "to_book",
      {
        date: "2026-02-01",
        description: " Spotify ",
        amount: -99,
        currency: "SEK",
      },
      [
        "/bokfor?transaktion=r1&tillbaka=%2F%3Fvy%3Dborja%26steg%3Dbank",
        "Spotify",
        "2026-02-01",
        "−99,00",
      ],
    ],
    [
      "bank_rows",
      {
        date: "2026-02-01",
        description: "Spotify",
        amount: 99,
        currency: "SEK",
      },
      ["/transactions?highlight=r1", "Spotify", "2026-02-01", "99,00"],
    ],
    [
      "matches",
      {
        date: "2026-02-01",
        description: null,
        amount: 99,
        currency: "SEK",
      },
      [
        "/transactions?highlight=r1",
        sv.hem.step_item_unnamed,
        "2026-02-01",
        "99,00",
      ],
    ],
    [
      "skattekonto",
      {
        transaktionsdatum: "2026-02-01",
        transaktionstext: "Moms",
        belopp_skatteverket: 1200.5,
      },
      ["/dit", "Moms", "2026-02-01", "1 200,50"],
    ],
    [
      "settlements",
      {
        payment_date: "2026-02-01",
        bank_reference: " ",
        provider_settlement_ref: "S-1",
        amount: 10,
        currency: "SEK",
      },
      ["/invoices/settlements?settlement=r1", "S-1", "2026-02-01", "10,00"],
    ],
    [
      "settlements",
      {
        payment_date: "2026-02-01",
        bank_reference: "BG 1",
        provider_settlement_ref: "S-1",
        amount: 10,
        currency: "SEK",
      },
      ["/invoices/settlements?settlement=r1", "BG 1", "2026-02-01", "10,00"],
    ],
    [
      "collected_payments",
      {
        paid_at: "2026-02-01",
        provider_payment_ref: "P-1",
        total: 10,
        invoice: null,
      },
      ["/invoices/settlements?payment=r1", "P-1", "2026-02-01", "10,00"],
    ],
    [
      "collection_decision",
      {
        invoice_id: "i1",
        next_action_date: null,
        outstanding_total: 10,
        currency: "SEK",
        invoice,
      },
      ["/invoices/i1", "Acme AB · F1", "", "10,00"],
    ],
    [
      "held_documents",
      { file_name: "a.pdf", created_at: "2026-02-01T08:00:00Z" },
      ["/arkiv/dokument/r1", "a.pdf", "2026-02-01"],
    ],
    [
      "unclassified",
      {
        created_at: "2026-02-03T08:00:00Z",
        document_attachments: {
          file_name: "a.pdf",
          created_at: "2026-02-01T08:00:00Z",
        },
      },
      ["/dit", "a.pdf", "2026-02-01"],
    ],
    [
      "field_review",
      { created_at: "2026-02-01T08:00:00Z", document: { file_name: "a.pdf" } },
      ["/dit", "a.pdf", "2026-02-01"],
    ],
    [
      "peppol_failed",
      { ...invoice, invoice_date: "2026-02-01", total: 10, currency: "SEK" },
      ["/invoices/r1", "Acme AB · F1", "2026-02-01", "10,00"],
    ],
    [
      "deadlines",
      { title: "Moms", due_date: "2026-02-01" },
      ["/dit", "Moms", "2026-02-01"],
    ],
    [
      "agreement_missed",
      {
        agreement_id: "a1",
        due_on: "2026-02-01",
        amount: 4500,
        currency: "SEK",
        agreement: { title: "Billeasing", counterparty_name: "Volvofinans" },
      },
      ["/arkiv/avtal/a1", "Volvofinans · Billeasing", "2026-02-01", "4 500,00"],
    ],
  ])("%s: names, dates and opens each table row", async (kind, row, shown) => {
    expect(await list(kind, [{ id: "r1", ...row }])).toEqual([shown]);
    expect(paths()).toEqual([`/dashboard/step-items?kind=${kind}`]);
  });

  it("lists the verifikat without underlag through their own route", async () => {
    const row = {
      id: "v1",
      voucher_series: "A",
      voucher_number: 12,
      entry_date: "2026-02-01",
      description: "Kaffe",
    };
    expect(await list("missing_underlag", [row])).toEqual([
      ["/bookkeeping/v1", "A12 · Kaffe", "2026-02-01"],
    ]);
    expect(paths()).toEqual([
      "/bookkeeping/journal-entries?missing_underlag=true&limit=8",
    ]);
  });

  const supplierInvoice = (
    id: string,
    due_date: string,
    more: Record<string, unknown>,
  ) => ({
    id,
    due_date,
    supplier: { name: "Telia" },
    supplier_invoice_number: id,
    remaining_amount: 50,
    total: 100,
    currency: "SEK",
    is_credit_note: false,
    ...more,
  });

  it("attest: the invoices not settled, narrowed to the ones to attest, soonest first", async () => {
    const rows = await list("attest", [
      supplierInvoice("s1", "2026-02-02", { status: "registered" }),
      supplierInvoice("s2", "2026-02-01", { status: "registered" }),
      supplierInvoice("s3", "2026-01-01", { status: "approved" }),
    ]);
    expect(paths()).toEqual(["/supplier-invoices?status=unsettled"]);
    expect(rows.map((row) => row.slice(0, 2))).toEqual([
      ["/supplier-invoices/s2", "Telia · s2"],
      ["/supplier-invoices/s1", "Telia · s1"],
    ]);
  });

  it("to_pay: asked for as the Att betala tab asks", async () => {
    const rows = await list("to_pay", [
      supplierInvoice("s3", "2026-01-01", { status: "approved" }),
    ]);
    expect(paths()).toEqual(["/supplier-invoices?status=to_pay"]);
    expect(rows).toEqual([
      ["/supplier-invoices/s3", "Telia · s3", "2026-01-01", "50,00"],
    ]);
  });

  it("inbox: the documents that need you, each with its door", async () => {
    mocks.apiFetch.mockResolvedValue(
      json({
        data: {
          items: [
            {
              id: "i1",
              status: "received",
              source: "email",
              created_at: "2026-02-01T08:00:00Z",
              channel_context: null,
              document_id: "d1",
              extracted_data: null,
              matched_transaction_id: null,
              created_supplier_invoice_id: null,
              created_journal_entry_id: null,
              email_from: "faktura@telia.se",
              email_subject: null,
              error_message: null,
            },
          ],
        },
      }),
    );
    show(<StepItems kind="inbox" total={1} href="/inkorg" />);
    expect(
      (
        await screen.findByRole("link", { name: "faktura@telia.se" })
      ).getAttribute("href"),
    ).toBe("/inkorg?fokus=i1");
    expect(screen.getByText(sv.hem.col_door)).toBeTruthy();
    expect(paths()).toEqual(["/extensions/ext/invoice-inbox/items?limit=200"]);
  });

  const given = Array.from({ length: 9 }, (_, n) => ({
    id: `g${n}`,
    name: `Rad ${n}`,
    date: `2026-02-0${n + 1}`,
    amount: 1,
    currency: null,
    href: `/x/${n}`,
  }));

  it("given: reads nothing, shows eight, links to all and tells the step", async () => {
    const tell = vi.fn();
    show(
      <StepSummarySink.Provider value={tell}>
        <StepItems kind="given" total={9} href="/alla" items={given} />
      </StepSummarySink.Provider>,
    );
    expect(screen.getAllByRole("row")).toHaveLength(9);
    expect(
      screen.getByRole("link", { name: "Visa alla 9" }).getAttribute("href"),
    ).toBe("/alla");
    expect(mocks.apiFetch).not.toHaveBeenCalled();
    expect(tell).toHaveBeenCalledWith({
      earliest: "2026-02-01",
      sum: { value: 9, currency: "SEK" },
    });
  });

  it("a failed read says so and reads again", async () => {
    mocks.apiFetch.mockResolvedValueOnce(json({}, 500));
    mocks.apiFetch.mockResolvedValueOnce(json({ data: [] }));
    show(<StepItems kind="deadlines" total={1} href="/deadlines" />);
    fireEvent.click(
      await screen.findByRole("button", { name: sv.common.retry }),
    );
    expect(
      (
        await screen.findByRole("link", { name: sv.hem.step_open })
      ).getAttribute("href"),
    ).toBe("/deadlines");
    expect(mocks.apiFetch).toHaveBeenCalledTimes(2);
  });

  it("a table read without a company is a failure, not an empty list", async () => {
    show(<StepItems kind="deadlines" total={1} href="/deadlines" />, null);
    await screen.findByRole("button", { name: sv.common.retry });
    expect(mocks.apiFetch).not.toHaveBeenCalled();
  });
});

describe("HemDone", () => {
  const op = (id: string, resolved_at: string, more = {}) => ({
    id,
    operation_number: 7,
    title: id,
    status: "committed",
    resolved_at,
    created_at: "2026-01-01T00:00:00Z",
    ...more,
  });
  const answer = (committed: unknown, rejected: unknown) =>
    mocks.apiFetch.mockImplementation(async (path: string) =>
      json(path.includes("status=committed") ? committed : rejected),
    );

  it("merges the approved and the rejected, newest first, a day at a time", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 4, 20, 12));
    const at = (d: number, h: number, y = 2026) =>
      new Date(y, 4, d, h, 5).toISOString();
    answer(
      {
        data: [
          op("Idag A", at(20, 9)),
          op("Förra året", at(3, 9, 2025), { operation_number: null }),
        ],
        count: 60,
      },
      {
        data: [
          op("Idag B", at(20, 8), { status: "rejected" }),
          op("Igår", at(19, 8), { status: "failed_partial" }),
          op("Måndag", at(18, 8), { status: "rejected" }),
        ],
        count: 3,
      },
    );
    show(<HemDone />);

    await screen.findByText("Idag A");
    expect(paths()).toEqual([
      "/pending-operations?status=committed&order=desc&limit=50",
      "/pending-operations?status=rejected&order=desc&limit=50",
    ]);
    expect(
      screen.getAllByRole("listitem").map((row) => row.textContent),
    ).toEqual([
      "09:05#7Förslag 7Idag AGodkänd",
      "08:05#7Förslag 7Idag BAvvisad",
      `08:05#7Förslag 7Igår${sv.pending.badge_failed_partial}`,
      "08:05#7Förslag 7MåndagAvvisad",
      "09:05Förra åretGodkänd",
    ]);
    expect(
      screen
        .getAllByRole("heading", { level: 3 })
        .map((heading) => heading.textContent),
    ).toEqual([
      "I dag, onsdag 20 maj2",
      "I går, tisdag 19 maj1",
      "Måndag 18 maj1",
      "2025-05-031",
    ]);
    expect(screen.getByRole("heading", { level: 2 }).textContent).toContain(
      "63",
    );
    expect(
      screen
        .getByRole("link", { name: sv.hem.done_open_rutin })
        .getAttribute("href"),
    ).toBe("/pending");
  });

  it("an empty log says so", async () => {
    answer({ data: [], count: 0 }, { data: [], count: 0 });
    show(<HemDone />);
    await screen.findByText(sv.hem.done_empty);
  });

  it("one failed read fails the log, and it can be read again", async () => {
    mocks.apiFetch.mockResolvedValueOnce(json({}, 500));
    answer({ data: [], count: 0 }, { data: [], count: 0 });
    show(<HemDone />);
    await screen.findByText(sv.hem.done_load_failed);
    fireEvent.click(screen.getByRole("button"));
    await screen.findByText(sv.hem.done_empty);
  });
});

describe("HemFirstThing", () => {
  const first = (props: Partial<ComponentProps<typeof HemFirstThing>>) =>
    show(
      <HemFirstThing
        kind="book_bank_rows"
        lead="nothing"
        after={[]}
        clients={[]}
        bankHref="/import?mode=psd2"
        bankFileHref="/import?mode=bank"
        inboxHref="/inkorg"
        companyId="c1"
        proposals={2}
        readingAnswers={false}
        {...props}
      />,
    );
  const href = (name: string) =>
    screen.getByRole("link", { name }).getAttribute("href");
  const words = sv.dashboard;

  it.each([
    ["approve_proposals", words.first_thing_approve_action, "/pending"],
    ["connect_bank", words.first_thing_connect_action, "/import?mode=psd2"],
    ["import_bank_file", words.first_thing_import_action, "/import?mode=bank"],
    ["go_through_documents", words.first_thing_documents_action, "/inkorg"],
  ] as const)("%s leads to its page", (kind, label, to) => {
    first({ kind });
    expect(href(label)).toBe(to);
  });

  it("names what is in, and lists what comes after from two", () => {
    first({
      lead: "books_and_bank",
      clients: ["claude"],
      after: [
        { category: "inbox_document", count: 4 },
      ] as unknown as ComponentProps<typeof HemFirstThing>["after"],
    });
    expect(
      within(screen.getByLabelText(words.first_thing_in_label))
        .getAllByRole("listitem")
        .map((mark) => mark.textContent),
    ).toEqual([
      words.first_thing_in_books,
      words.first_thing_in_bank,
      "Claude",
    ]);
    const after = screen.getByRole("link", { name: /^2.*4$/ });
    expect(after.getAttribute("href")).toBe("/inkorg");
  });

  it("hands the bank rows to a connected AI with the prompt", () => {
    first({ clients: ["claude"] });
    press("Öppna i Claude");
    expect(mocks.openAi).toHaveBeenCalledTimes(1);
    expect(decodeURIComponent(mocks.openAi.mock.calls[0][0])).toContain(
      words.first_thing_book_prompt.slice(0, 20),
    );
    expect(href(words.first_thing_book_here_alt)).toBe(
      "/transactions?view=inbox",
    );
  });

  it("closes for this company, and says when that failed", async () => {
    mocks.saveUiState.mockResolvedValueOnce(json({}, 500));
    first({});
    press(words.first_thing_show_all);
    await screen.findByText(words.first_thing_close_failed);
    expect(mocks.refresh).not.toHaveBeenCalled();
    mocks.saveUiState.mockResolvedValueOnce(json({}));
    press(words.first_thing_show_all);
    await waitFor(() => expect(mocks.refresh).toHaveBeenCalled());
    expect(mocks.saveUiState).toHaveBeenLastCalledWith({
      first_thing_closed: { c1: expect.any(String) },
    });
  });

  it("reads the page again while answers are gone through", () => {
    vi.useFakeTimers();
    first({ readingAnswers: true });
    screen.getByText(words.first_thing_reading_answers);
    act(() => vi.advanceTimersByTime(20_000));
    expect(mocks.refresh).toHaveBeenCalledTimes(1);
  });

  it("connects the bank in place, and reads the page again only after a connection", async () => {
    mocks.bank.status = "available";
    first({ kind: "connect_bank" });
    press(words.first_thing_connect_action);
    fireEvent.click(await screen.findByRole("button", { name: "close" }));
    expect(mocks.refresh).not.toHaveBeenCalled();
    press(words.first_thing_connect_action);
    fireEvent.click(await screen.findByRole("button", { name: "connected" }));
    press("close");
    expect(mocks.refresh).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("HemQuestionFirst", () => {
  const questions: WalkQuestion[] = [
    {
      question_id: "q1",
      question: "Är bilen privat?",
      why: "Momsen beror på det",
      options: [{ id: "yes", label: "Ja" }],
    },
    { question_id: "q2", question: "Vad köptes?", why: null, options: [] },
  ];
  const words = sv.dashboard;
  const sent = () =>
    mocks.apiFetch.mock.calls.map(([path, init]) => [
      path,
      init.method,
      JSON.parse(init.body),
    ]);

  it("walks the questions, saves each answer and then the walk", async () => {
    mocks.apiFetch.mockImplementation(async () => json({ data: {} }));
    mocks.saveUiState.mockResolvedValue(json({}));
    show(<HemQuestionFirst questions={questions} companyId="c1" />);
    press("Ja");
    await screen.findByRole("heading", { name: "Vad köptes?" });
    fireEvent.change(screen.getByLabelText(words.question_first_text_label), {
      target: { value: "  En skrivare " },
    });
    press(words.question_first_submit);
    await screen.findByText(words.question_first_done_title);
    screen.getByText(words.question_first_done_why);
    expect(sent()).toEqual([
      ["/questions/q1/answer", "POST", { option_id: "yes" }],
      ["/questions/q2/answer", "POST", { text: "En skrivare" }],
    ]);
    await waitFor(() => expect(mocks.refresh).toHaveBeenCalledTimes(1));
    expect(mocks.saveUiState.mock.calls).toEqual([
      [{ hem_questions_passed: { c1: expect.any(String) } }],
    ]);
  });

  it("undoes the last answer and goes back to its question", async () => {
    mocks.apiFetch.mockImplementation(async () => json({ data: {} }));
    show(<HemQuestionFirst questions={questions} companyId="c1" />);
    press("Ja");
    await screen.findByRole("heading", { name: "Vad köptes?" });
    press(words.question_first_undo);
    await screen.findByRole("heading", { name: "Är bilen privat?" });
    expect(sent()[1]).toEqual(["/questions/q1/reopen", "POST", {}]);
  });

  it("a refused answer stays on the question and says why", async () => {
    mocks.apiFetch.mockResolvedValue(
      json({ error: { code: "X", message: "Frågan är stängd" } }, 409),
    );
    show(<HemQuestionFirst questions={questions} companyId="c1" />);
    press("Ja");
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Frågan är stängd",
    );
    screen.getByRole("heading", { name: "Är bilen privat?" });
  });

  it("a walk passed with Inte nu writes no answer, and a failed save can be tried again", async () => {
    mocks.saveUiState.mockResolvedValueOnce(json({}, 500));
    mocks.saveUiState.mockResolvedValueOnce(json({}));
    show(<HemQuestionFirst questions={questions} companyId="c1" />);
    press(words.question_first_not_now);
    press(words.question_first_not_now);
    await screen.findByText(words.first_thing_close_failed);
    expect(screen.queryByText(words.question_first_done_why)).toBeNull();
    press(words.question_first_retry);
    await waitFor(() => expect(mocks.refresh).toHaveBeenCalled());
    expect(mocks.apiFetch).not.toHaveBeenCalled();
  });
});
