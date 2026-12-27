// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import type {
  BalansrapportReport,
  BalansrapportSection,
  DimensionPnlReport,
  IncomeStatementReport,
  ResultatrapportReport,
} from "@/types";
import BalansrapportView from "./lazy-views/BalansrapportView";
import DimensionPnlView from "./lazy-views/DimensionPnlView";
import GeneralLedgerView from "./lazy-views/GeneralLedgerView";
import IncomeStatementView from "./lazy-views/IncomeStatementView";
import JournalRegisterView from "./lazy-views/JournalRegisterView";
import ResultatrapportView from "./lazy-views/ResultatrapportView";

/**
 * reports.web.04 part 3 (Accounted tests only the huvudbok's export link, heads and search box, general-ledger-*.test.tsx):
 * huvudboken, grundboken, resultaträkningen, resultatrapporten, balansrapporten and resultat per dimension, with the
 * report hooks as they are and the network answered here.
 */

const state = vi.hoisted(() => ({ dimensions: [] as unknown[] }));
vi.mock("@/lib/browser/api-auth", () => ({
  withApiAuth: async (_url: string, init: RequestInit) => init,
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useAccounts: () => ({ accounts: [] }),
  useDimensions: () => ({ dimensions: state.dimensions }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@/components/reports/ReportExportMenu", () => ({
  ReportExportMenu: ({
    items,
  }: {
    items: { format: string; href: string }[];
  }) =>
    items.map((item) => (
      <a key={item.format} href={item.href}>
        {item.format}
      </a>
    )),
}));
vi.mock("@/components/reports/IncomeExpenseChart", () => ({
  IncomeExpenseChart: ({ months }: { months: unknown[] }) => (
    <div data-testid="chart">{months.length}</div>
  ),
}));
vi.mock("@/components/kpi/KPIFreshness", () => ({
  KPIFreshness: () => <div>färskhet</div>,
}));

/** Answers by the path after /reports/, given the query. */
let answers: Record<string, (query: URLSearchParams) => unknown>;
const fetched = (path: string) =>
  fetchMock.mock.calls
    .map(([url]) => new URL(url as string))
    .filter((url) => url.pathname === `/reports/${path}`)
    .map((url) => Object.fromEntries(url.searchParams));
const fetchMock = vi.fn(async (input: string, _init?: RequestInit) => {
  const url = new URL(input);
  const answer = answers[url.pathname.replace("/reports/", "")]?.(
    url.searchParams,
  );
  return answer === undefined
    ? new Response(
        JSON.stringify({ error: { code: "X", message: "Det gick inte." } }),
        { status: 500 },
      )
    : new Response(JSON.stringify(answer), { status: 200 });
});

beforeEach(() => {
  answers = {};
  state.dimensions = [];
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const wrap = (element: ReactElement) => (
  <QueryClientProvider client={new QueryClient()}>
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{element}</TooltipProvider>
    </IntlProvider>
  </QueryClientProvider>
);
const show = (element: ReactElement) => render(wrap(element));
const plain = (text: string | null | undefined) =>
  (text ?? "").replace(/\s/g, " ").replace(/−/g, "-");
const text = () => plain(document.body.textContent);
/** Every table row on screen, its cells joined. */
const rows = (selector = "tbody tr") =>
  [...document.querySelectorAll(selector)].map((row) =>
    [...row.children].map((cell) => plain(cell.textContent)).join("|"),
  );
const href = (name: string) =>
  screen.getByRole("link", { name }).getAttribute("href");
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const drilldown = {
  href: (account: string) => `/reports/huvudbok?account=${account}`,
  navigate: vi.fn(),
};
const PERIOD = { start: "2026-01-01", end: "2026-12-31" };
const RANGE = { fromDate: "2026-03-01", toDate: "2026-03-31" };

const line = (
  number: number,
  debit: number,
  credit: number,
  balance: number,
  extra: object = {},
) => ({
  date: `2026-03-${number}`,
  voucher_series: "A",
  voucher_number: number,
  journal_entry_id: `e${number}`,
  description: `Rad ${number}`,
  source_type: "manual",
  debit,
  credit,
  balance,
  ...extra,
});
const account = (number: string, extra: object = {}) => ({
  account_number: number,
  account_name: `Konto ${number}`,
  opening_balance: 1000,
  closing_balance: 1150,
  total_debit: 200,
  total_credit: 50,
  line_count: 2,
  ...extra,
});

describe("GeneralLedgerView", () => {
  const LINES = [
    line(11, 200, 0, 1200, { dimensions: { "6": "P1", "1": "KS1" } }),
    line(12, 0, 50, 1150),
  ];
  const ledger = (accounts: object[], lines_included = true) => ({
    data: { accounts, period: PERIOD, lines_included },
  });

  it("shows each account's lines with their balance, and links every verifikat", async () => {
    answers["general-ledger/accounts"] = () =>
      ledger([account("1930", { lines: LINES })]);
    show(<GeneralLedgerView periodId="p" initialAccountFilter={null} />);
    await screen.findByText("Rad 11");
    expect(rows()).toEqual([
      "A11|2026-03-11|Rad 11KS1 · P1|200,00||1 200,00",
      "A12|2026-03-12|Rad 12||50,00|1 150,00",
    ]);
    expect(rows("tfoot tr")).toEqual([
      "Summa / Utgående balans|200,00|50,00|1 150,00",
    ]);
    expect(href("A11")).toBe("/bookkeeping/e11");
    expect(text()).toContain("Period 2026-01-01 till 2026-12-31 · 1 konton");
    expect(text()).toContain("IB: 1 000,00 kr");
  });

  it("steps a head through ascending, descending and ledger order, with the balance only in date order", async () => {
    answers["general-ledger/accounts"] = () =>
      ledger([account("1930", { lines: LINES })]);
    show(<GeneralLedgerView periodId="p" initialAccountFilter={null} />);
    await screen.findByText("Rad 11");
    const order = () => rows().map((row) => row.split("|")[0]);
    const balances = () => rows().map((row) => row.split("|")[5]);
    const voucher = () => button("Sortera efter Ver.nr");
    fireEvent.click(voucher());
    expect(order()).toEqual(["A11", "A12"]);
    expect(balances()).toEqual(["", ""]);
    fireEvent.click(voucher());
    expect(order()).toEqual(["A12", "A11"]);
    fireEvent.click(voucher());
    expect(order()).toEqual(["A11", "A12"]);
    expect(balances()).toEqual(["1 200,00", "1 150,00"]);
    fireEvent.click(button("Sortera efter Datum"));
    expect(order()).toEqual(["A12", "A11"]);
    expect(balances()).toEqual(["1 150,00", "1 200,00"]);
  });

  it("narrows an account from two characters on, sums what it found and keeps the account's total", async () => {
    answers["general-ledger/accounts"] = () =>
      ledger([account("1930", { lines: LINES })]);
    show(<GeneralLedgerView periodId="p" initialAccountFilter={null} />);
    await screen.findByText("Rad 11");
    vi.useFakeTimers();
    const search = (value: string) => {
      fireEvent.change(screen.getByRole("searchbox"), { target: { value } });
      act(() => {
        vi.advanceTimersByTime(300);
      });
    };
    search("5");
    expect(rows()).toHaveLength(2);
    search("50 kr");
    expect(rows()).toEqual(["A12|2026-03-12|Rad 12||50,00|"]);
    expect(rows("tfoot tr")).toEqual([
      "Summa för 1 rad som matchar sökningen|0,00|50,00|",
      "Hela kontot: summa / utgående balans|200,00|50,00|1 150,00",
    ]);
    search("finns inte");
    expect(text()).toContain("Inga rader matchar sökningen.");
    fireEvent.click(button(sv.common.clear_search));
    act(() => {
      vi.advanceTimersByTime(300);
    });
    expect(rows()).toHaveLength(2);
  });

  it("applies the account range on Filtrera, and clears a range that holds nothing", async () => {
    answers["general-ledger/accounts"] = (query) =>
      ledger(
        query.get("account_from") === "9000"
          ? []
          : [account("1930", { lines: LINES }), account("1940", { lines: [] })],
      );
    show(<GeneralLedgerView periodId="p" initialAccountFilter={null} />);
    const from = await screen.findByLabelText("Konto från");
    fireEvent.change(from, { target: { value: "9000" } });
    fireEvent.change(screen.getByLabelText("Konto till"), {
      target: { value: "9100" },
    });
    expect(fetched("general-ledger/accounts")).toHaveLength(1);
    fireEvent.click(button("Filtrera"));
    await screen.findByText(/Inga konton i intervallet 9000-9100\./);
    expect(fetched("general-ledger/accounts")[1]).toEqual({
      period_id: "p",
      account_from: "9000",
      account_to: "9100",
    });
    fireEvent.click(button("Rensa intervallet"));
    await screen.findByText("Rad 11");
    expect(fetched("general-ledger/accounts")[2]).toEqual({ period_id: "p" });
    // Unchanged, Filtrera asks again.
    fireEvent.click(button("Filtrera"));
    await waitFor(() =>
      expect(fetched("general-ledger/accounts")).toHaveLength(4),
    );
  });

  it("takes over the account of a later drill-down", async () => {
    answers["general-ledger/accounts"] = () =>
      ledger([account("1930", { lines: LINES })]);
    const { rerender } = show(
      <GeneralLedgerView periodId="p" initialAccountFilter="1930" />,
    );
    await screen.findByText("Rad 11");
    rerender(
      wrap(<GeneralLedgerView periodId="p" initialAccountFilter="1510" />),
    );
    await waitFor(() =>
      expect(fetched("general-ledger/accounts").at(-1)).toEqual({
        period_id: "p",
        account_from: "1510",
        account_to: "1510",
      }),
    );
    expect(
      ((await screen.findByLabelText("Konto från")) as HTMLInputElement).value,
    ).toBe("1510");
  });

  it("reads a large ledger's account when it is opened, on by the cursor, and by offset once sorted", async () => {
    answers["general-ledger/accounts"] = () =>
      ledger([account("1930"), account("1940", { line_count: 0 })], false);
    answers["general-ledger/lines"] = (query) => {
      if (query.get("sort"))
        return {
          data: query.get("offset")
            ? { lines: [LINES[0]], next_offset: null, line_count: 2 }
            : { lines: [LINES[1]], next_offset: 1, line_count: 2 },
        };
      return {
        data: query.get("after_line")
          ? { lines: [LINES[1]], next: null }
          : {
              lines: [LINES[0]],
              next: { date: "2026-03-11", voucher_number: 11, line_id: "l1" },
            },
      };
    };
    show(
      <GeneralLedgerView
        periodId="p"
        initialAccountFilter={null}
        dateRange={RANGE}
      />,
    );
    await screen.findByText("Inga rader i perioden");
    expect(text()).toContain("2 rader i perioden. Öppna ett konto");
    expect(fetched("general-ledger/lines")).toEqual([]);
    fireEvent.click(button("Visa 2 rader"));
    fireEvent.click(await screen.findByText("Visa fler (1 av 2)"));
    await screen.findByText("Rad 12");
    const base = {
      period_id: "p",
      from_date: "2026-03-01",
      to_date: "2026-03-31",
      account: "1930",
    };
    expect(fetched("general-ledger/lines")).toEqual([
      base,
      {
        ...base,
        after_date: "2026-03-11",
        after_voucher: "11",
        after_line: "l1",
      },
    ]);
    expect(rows()).toHaveLength(2);

    fireEvent.click(button("Sortera efter Ver.nr"));
    fireEvent.click(button("Sortera efter Ver.nr"));
    fireEvent.click(await screen.findByText("Visa fler (1 av 2)"));
    await waitFor(() =>
      expect(fetched("general-ledger/lines").at(-1)).toEqual({
        ...base,
        sort: "voucher_desc",
        offset: "1",
      }),
    );
    await waitFor(() =>
      expect(rows().map((row) => row.split("|")[0])).toEqual(["A12", "A11"]),
    );
  });

  it("keeps the account when its lines fail, and asks for them again", async () => {
    answers["general-ledger/accounts"] = () => ledger([account("1930")], false);
    show(<GeneralLedgerView periodId="p" initialAccountFilter="1930" />);
    await screen.findByText("Det gick inte.");
    answers["general-ledger/lines"] = () => ({
      data: { lines: LINES, next: null },
    });
    fireEvent.click(button("Försök igen"));
    await screen.findByText("Rad 12");
  });

  it("says when the period has no verifikat, and offers a failed read again", async () => {
    show(<GeneralLedgerView periodId="p" initialAccountFilter={null} />);
    await screen.findByText("Det gick inte.");
    answers["general-ledger/accounts"] = () => ledger([]);
    fireEvent.click(button("Försök igen"));
    await screen.findByText("Inga verifikationer i perioden");
  });
});

describe("JournalRegisterView", () => {
  const entry = (number: number, extra: object = {}) => ({
    voucher_series: "A",
    voucher_number: number,
    date: "2026-03-11",
    description: `Köp ${number}`,
    source_type: "manual",
    status: "posted",
    lines: [
      {
        account_number: "5010",
        account_name: "Lokalhyra",
        debit: 100,
        credit: 0,
      },
      {
        account_number: "1930",
        account_name: "Företagskonto",
        debit: 0,
        credit: 100,
      },
    ],
    total_debit: 100,
    total_credit: 100,
    ...extra,
  });
  const totals = {
    total_entries: 2,
    total_debit: 200,
    total_credit: 200,
    period: PERIOD,
  };

  it("lists the period in registration order with its totals, and unfolds a verifikat", async () => {
    answers["journal-register/page"] = () => ({
      data: {
        entries: [entry(1), entry(2, { status: "reversed" })],
        next: null,
        totals,
      },
    });
    show(<JournalRegisterView periodId="p" />);
    await screen.findByText("Köp 1");
    expect(rows()).toEqual([
      "|A1|2026-03-11|Köp 1|manual|100,00|100,00",
      "|A2|2026-03-11|Köp 2Makulerad|manual|100,00|100,00",
    ]);
    expect(rows("tfoot tr")).toEqual(["Summa|200,00|200,00"]);
    expect(text()).toContain("till 2026-12-31 · 2 verifikationer");
    expect(new URL(href("xlsx") as string).search).toBe("?period_id=p");
    fireEvent.click(screen.getByText("Köp 1"));
    expect(rows().slice(1, 3)).toEqual([
      "||5010|Lokalhyra||100,00|",
      "||1930|Företagskonto|||100,00",
    ]);
    fireEvent.click(screen.getByText("Köp 1"));
    expect(rows()).toHaveLength(2);
  });

  it("appends the next page by its cursor, and keeps the list when that page fails", async () => {
    answers["journal-register/page"] = (query) =>
      query.get("after_id")
        ? undefined
        : {
            data: {
              entries: [entry(1)],
              next: { voucher_series: "A", voucher_number: 1, id: "e1" },
              totals,
            },
          };
    show(<JournalRegisterView periodId="p" />);
    fireEvent.click(await screen.findByText("Visa fler (1 av 2)"));
    await screen.findByText("Kunde inte hämta fler verifikationer");
    screen.getByText("Köp 1");
    expect(fetched("journal-register/page").at(-1)).toEqual({
      period_id: "p",
      after_series: "A",
      after_number: "1",
      after_id: "e1",
    });
    answers["journal-register/page"] = () => ({
      data: { entries: [entry(2)], next: null },
    });
    fireEvent.click(button("Försök igen"));
    await screen.findByText("Köp 2");
    expect(rows()).toHaveLength(2);
  });

  it("opens another period collapsed", async () => {
    answers["journal-register/page"] = () => ({
      data: { entries: [entry(1)], next: null, totals },
    });
    const { rerender } = show(<JournalRegisterView periodId="p" />);
    fireEvent.click(await screen.findByText("Köp 1"));
    expect(rows()).toHaveLength(3);
    rerender(wrap(<JournalRegisterView periodId="q" />));
    await waitFor(() =>
      expect(fetched("journal-register/page").at(-1)).toEqual({
        period_id: "q",
      }),
    );
    await screen.findByText("Köp 1");
    expect(rows()).toHaveLength(1);
  });

  it("says when the period is empty, and offers a failed read again", async () => {
    show(<JournalRegisterView periodId="p" />);
    await screen.findByText("Det gick inte.");
    answers["journal-register/page"] = () => ({
      data: { entries: [], next: null, totals },
    });
    fireEvent.click(button("Försök igen"));
    await screen.findByText("Inga verifikationer i perioden");
  });
});

describe("IncomeStatementView", () => {
  const section = (title: string, number: string, amount: number) => ({
    title,
    rows: [{ account_number: number, account_name: title, amount }],
    subtotal: amount,
  });
  const report = (
    financial_sections: IncomeStatementReport["financial_sections"],
  ): IncomeStatementReport => ({
    revenue_sections: [section("Försäljning", "3001", 1000)],
    total_revenue: 1000,
    expense_sections: [section("Lokalhyra", "5010", 400)],
    total_expenses: 400,
    financial_sections,
    total_financial: 0,
    net_result: 499.5,
    period: PERIOD,
  });
  const view = () => (
    <IncomeStatementView
      periodId="p"
      dateRange={RANGE}
      dimensionFilter={{ dimNo: "6", code: "P1" }}
      drilldown={drilldown}
    />
  );

  it("sets class 8 in the uppställningsform's blocks around Resultat efter finansiella poster", async () => {
    answers["income-statement"] = () => ({
      data: report([
        section("Bokslutsdispositioner 88", "8811", -50),
        section("Räntekostnader", "8410", -0.5),
        section("Skatt", "8910", -50),
      ]),
      data_status: { unavailable: true },
    });
    answers["monthly-breakdown"] = () => ({
      data: { months: [{ label: "jan", income: 1, expenses: 1 }] },
    });
    show(view());
    await screen.findByText("Resultat före bokslutstransaktioner");
    const order = [
      "färskhet",
      "Summa rörelseintäkter1 000,00 kr",
      "Summa rörelsekostnader-400,00 kr",
      "Rörelseresultat600,00 kr",
      "Summa finansiella poster-0,50 kr",
      "Resultat efter finansiella poster599,50 kr",
      "Summa bokslutsdispositioner-50,00 kr",
      "Summa skatter-50,00 kr",
      "Resultat före bokslutstransaktioner499,50 kr",
    ].map((part) => text().indexOf(part));
    expect(order).not.toContain(-1);
    expect(order).toEqual([...order].sort((a, b) => a - b));
    expect((await screen.findByTestId("chart")).textContent).toBe("1");
    // The chart is the whole period, but the same dimension.
    expect(fetched("monthly-breakdown")).toEqual([
      { period_id: "p", dim_no: "6", dim_code: "P1" },
    ]);
    expect(
      Object.fromEntries(new URL(href("pdf") as string).searchParams),
    ).toEqual({
      period_id: "p",
      from_date: "2026-03-01",
      to_date: "2026-03-31",
      dim_no: "6",
      dim_code: "P1",
    });
  });

  it("leaves out the line without financial items, and the chart when its read fails", async () => {
    answers["income-statement"] = () => ({ data: report([]) });
    show(view());
    await screen.findByText("Rörelseresultat");
    await waitFor(() => expect(fetched("monthly-breakdown")).toHaveLength(1));
    expect(text()).not.toContain("Resultat efter finansiella poster");
    expect(text()).not.toContain("färskhet");
    expect(screen.queryByTestId("chart")).toBeNull();
    screen.getByText("Rörelsekostnader");
  });
});

describe("ResultatrapportView", () => {
  const figures = (
    budget: number,
    deviation: number,
    deviation_percent: number | null,
  ) => ({ budget, deviation, deviation_percent });
  const row = (number: string, current: number, budget?: object) => ({
    account_number: number,
    account_name: `Konto ${number}`,
    current_period: current,
    prior_period: 10,
    ...(budget ? { budget } : {}),
  });
  const sub = (key: string, label: string, above: boolean, number: string) => ({
    key,
    label,
    total_label: `Summa ${label}`,
    above_result_after_financial: above,
    rows: [row(number, -5)],
    subtotal_current: -5,
    subtotal_prior: 10,
  });
  const report = (extra: object = {}) =>
    ({
      groups: [
        {
          class: 3,
          class_label: "Intäkter",
          rows: [row("3001", 1000, figures(800, 200, 25))],
          subtotal_current: 1000,
          subtotal_prior: 10,
          subtotal_budget: figures(800, 200, 25),
        },
        {
          class: 8,
          class_label: "Finansiellt",
          rows: [],
          subtotal_current: -10,
          subtotal_prior: 20,
          subgroups: [
            sub("skatter", "Skatter", false, "8910"),
            sub("finansiella_poster", "Finansiella poster", true, "8410"),
          ],
        },
      ],
      result_after_financial: {
        label: "Resultat efter finansiella poster",
        current: 995,
        prior: 20,
        budget: figures(1000, -5, -0.5),
      },
      net_result_current: 990,
      net_result_prior: 30,
      period: PERIOD,
      prior_period: { start: "2025-01-01", end: "2025-12-31" },
      ...extra,
    }) as unknown as ResultatrapportReport;
  const view = (budgetId: string | null = null) => (
    <ResultatrapportView
      periodId="p"
      dateRange={RANGE}
      budgetId={budgetId}
      drilldown={drilldown}
    />
  );

  it("puts Resultat efter finansiella poster between the class-8 blocks, and drills in from a row", async () => {
    answers.resultatrapport = () => ({
      data: report({ latest_vouchers: [{ series: "A", last_number: 214 }] }),
    });
    show(view());
    await screen.findByText("Konto 3001");
    expect(rows()).toEqual([
      "Intäkter",
      "3001|Konto 3001|1 000,00|10,00",
      "Summa|1 000,00|10,00",
      "Finansiellt",
      "Finansiella poster",
      "8410|Konto 8410|-5,00|10,00",
      "Summa Finansiella poster|-5,00|10,00",
      "Resultat efter finansiella poster|995,00|20,00",
      "Skatter",
      "8910|Konto 8910|-5,00|10,00",
      "Summa Skatter|-5,00|10,00",
    ]);
    expect(text()).toContain("Senaste bokförda verifikat: A 214");
    expect(text()).toContain("Beräknat resultat990,00 kr30,00 kr");
    expect(href("Konto 3001")).toBe("/reports/huvudbok?account=3001");
    fireEvent.click(screen.getAllByText("10,00")[0] as HTMLElement);
    expect(drilldown.navigate).toHaveBeenCalledWith(
      "/reports/huvudbok?account=3001",
    );
  });

  it("sets an applied budget beside the figures, and asks the files for it too", async () => {
    answers.resultatrapport = () => ({
      data: report({
        prior_period: null,
        budget: {
          name: "Budget 2026",
          applied: true,
          from_month: "2026-03",
          to_month: "2026-03",
        },
        net_result_budget: figures(1000, -10, -1),
      }),
    });
    show(view("b1"));
    await screen.findByText("Konto 3001");
    expect(rows("thead tr")).toEqual([
      "Konto|Kontonamn|Innevarande|Budget|Avvikelse|Avv. %|Föregående",
    ]);
    expect(rows()[1]).toBe("3001|Konto 3001|1 000,00|800,00|200,00|25,0 %|-");
    expect(rows()[7]).toBe(
      "Resultat efter finansiella poster|995,00|1 000,00|-5,00|-0,5 %|-",
    );
    // A row without a budget has blank budget cells.
    expect(rows()[5]).toBe("8410|Konto 8410|-5,00||||-");
    expect(text()).toContain("Budget 1 000,00 kr · avvikelse -10,00 kr");
    for (const name of ["pdf", "xlsx"])
      expect(new URL(href(name) as string).searchParams.get("budget_id")).toBe(
        "b1",
      );
  });

  it("says why a window that cuts a month shows no budget", async () => {
    answers.resultatrapport = () => ({
      data: report({ budget: { name: "B", applied: false } }),
    });
    show(view("b1"));
    await screen.findByText(/^Budgeten jämförs bara för hela månader/);
    expect(rows("thead tr")).toEqual([
      "Konto|Kontonamn|Innevarande|Föregående",
    ]);
  });

  it("says when the period has no result", async () => {
    answers.resultatrapport = () => ({ data: report({ groups: [] }) });
    show(view());
    await screen.findByText("Inga intäkter eller kostnader i perioden");
  });
});

describe("BalansrapportView", () => {
  const section = (
    label: string,
    extra: Partial<BalansrapportSection>,
  ): BalansrapportSection => ({
    key: label,
    label,
    total_label: `Summa ${label.toLowerCase()}`,
    rows: [],
    sections: [],
    subtotal_year_ib: 1,
    subtotal_ib: 2,
    subtotal_change: 3,
    subtotal_ub: 5,
    ...extra,
  });
  const report = (extra: object = {}): BalansrapportReport => ({
    groups: [
      {
        class: 1,
        class_label: "Tillgångar",
        sections: [
          section("Omsättningstillgångar", {
            note: "Kontrollera kontona.",
            sections: [
              section("Kassa och bank", {
                rows: [
                  {
                    account_number: "1930",
                    account_name: "Företagskonto",
                    year_ib: 1,
                    ib: 2,
                    period_change: 3,
                    ub: 5,
                  },
                ],
              }),
            ],
          }),
        ],
        subtotal_year_ib: 1,
        subtotal_ib: 2,
        subtotal_change: 3,
        subtotal_ub: 5,
      },
    ],
    total_assets_ub: 5,
    total_equity_liabilities_ub: -4,
    beraknat_resultat: 1,
    differens: 0,
    is_balanced: true,
    period: PERIOD,
    ...extra,
  });
  const view = () => (
    <BalansrapportView periodId="p" dateRange={RANGE} drilldown={drilldown} />
  );

  it("nests the accounts under their headings, each with its sum", async () => {
    answers.balansrapport = () => ({ data: report() });
    show(view());
    await screen.findByText("Balanserar");
    expect(rows()).toEqual([
      "Tillgångar",
      "Omsättningstillgångar",
      "Kontrollera kontona.",
      "Kassa och bank",
      "1930|Företagskonto|1,00|2,00|3,00|5,00",
      "Summa kassa och bank|1,00|2,00|3,00|5,00",
      "Summa omsättningstillgångar|1,00|2,00|3,00|5,00",
      "Summa Tillgångar|1,00|2,00|3,00|5,00",
    ]);
    expect(rows("thead tr")).toEqual([
      "Konto|Kontonamn|Ingående balans|Ingående saldo|Förändring|Utgående balans",
    ]);
    expect(href("Företagskonto")).toBe("/reports/huvudbok?account=1930");
    fireEvent.click(screen.getAllByText("3,00")[0] as HTMLElement);
    expect(drilldown.navigate).toHaveBeenCalledWith(
      "/reports/huvudbok?account=1930",
    );
    expect(new URL(href("xlsx") as string).pathname).toBe(
      "/reports/balansrapport/xlsx",
    );
  });

  it("names the difference and its cause when it does not balance", async () => {
    answers.balansrapport = () => ({
      data: report({
        is_balanced: false,
        imbalance_diagnosis: { differens: -12.5, message: "Resultat saknas." },
      }),
    });
    show(view());
    await screen.findByText("Balanserar ej");
    expect(text()).toContain("Differens: 12,50 kr");
    screen.getByText("Resultat saknas.");
  });

  it("says when the period has no balances", async () => {
    answers.balansrapport = () => ({ data: report({ groups: [] }) });
    show(view());
    await screen.findByText("Inga balansposter");
  });
});

describe("DimensionPnlView", () => {
  const report = (extra: object = {}): DimensionPnlReport => ({
    dimension: { sie_dim_no: "6", name: "Projekt" },
    columns: [
      { code: "P1", name: "Ett" },
      { code: null, name: null },
    ],
    groups: [
      {
        class: 3,
        class_label: "Intäkter",
        rows: [
          {
            account_number: "3001",
            account_name: "Försäljning",
            values: [1000, 0.001],
            total: 1000,
            budget_values: [800, 0],
            budget_total: 800,
          },
        ],
        subtotals: [1000, 0],
        subtotal_total: 1000,
        budget_subtotals: [800, 0],
        budget_subtotal_total: 800,
      },
    ],
    net_per_column: [1000, 0],
    net_total: 1000,
    period: { start: "2026-03-01", end: "2026-03-31" },
    budget_net_per_column: [800, 0],
    budget_net_total: 800,
    ...extra,
  });

  it("has a column per value, the untagged ones named, and the window it covers", async () => {
    answers["dimension-pnl"] = () => ({ data: report() });
    show(<DimensionPnlView periodId="p" dateRange={RANGE} />);
    await screen.findByText("Försäljning");
    expect(rows("thead tr")).toEqual([
      "Konto|Kontonamn|P1|(Utan dimension)|Totalt",
    ]);
    expect(rows()).toEqual([
      "Intäkter",
      "3001|Försäljning|1 000,00||1 000,00",
      "Summa|1 000,00|0,00|1 000,00",
      "Beräknat resultat||1 000,00|0,00|1 000,00 kr",
    ]);
    expect(text()).toContain("Period: 2026-03-01 till 2026-03-31");
    expect(screen.queryByText("Utfall")).toBeNull();
  });

  it("shows Utfall, Budget or Avvikelse in the same matrix", async () => {
    answers["dimension-pnl"] = () => ({
      data: report({ budget: { name: "B", applied: true } }),
    });
    show(<DimensionPnlView periodId="p" dateRange={RANGE} budgetId="b1" />);
    fireEvent.click(await screen.findByText("Budget"));
    expect(rows()[1]).toBe("3001|Försäljning|800,00||800,00");
    fireEvent.click(screen.getByText("Avvikelse"));
    expect(rows().slice(1)).toEqual([
      "3001|Försäljning|200,00||200,00",
      "Summa|200,00|0,00|200,00",
      "Beräknat resultat||200,00|0,00|200,00 kr",
    ]);
    expect(new URL(href("xlsx") as string).searchParams.get("budget_id")).toBe(
      "b1",
    );
  });

  it("pivots on another dimension, also from an empty or a failed one", async () => {
    state.dimensions = [
      { sie_dim_no: 6, name: "Projekt" },
      { sie_dim_no: 1, name: "Kostnadsställe" },
    ];
    answers["dimension-pnl"] = (query) =>
      query.get("dim_no") === "6"
        ? { data: report({ groups: [] }) }
        : undefined;
    show(<DimensionPnlView periodId="p" dateRange={RANGE} />);
    await screen.findByText("Inga taggade poster");
    fireEvent.click(button("Kostnadsställe"));
    await screen.findByText("Det gick inte.");
    expect(fetched("dimension-pnl").map((query) => query.dim_no)).toEqual([
      "6",
      "1",
    ]);
    fireEvent.click(button("Projekt"));
    await screen.findByText("Inga taggade poster");
  });

  it("says why a window that cuts a month shows no budget", async () => {
    answers["dimension-pnl"] = () => ({
      data: report({ budget: { name: "B", applied: false } }),
    });
    show(<DimensionPnlView periodId="p" dateRange={RANGE} budgetId="b1" />);
    await screen.findByText(/^Budgeten jämförs bara för hela månader/);
    expect(screen.queryByText("Utfall")).toBeNull();
  });
});
