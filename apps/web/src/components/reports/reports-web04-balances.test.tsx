// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import type { TrialBalanceRow } from "@/types";
import SupplierLedgerView from "./lazy-views/SupplierLedgerView";
import TrialBalanceView from "./lazy-views/TrialBalanceView";

/**
 * reports.web.04 part 4 (Accounted tests only leverantörsreskontran's aging row, reskontra-aging-cell.test.tsx, and the
 * drill-down wiring, drilldown-click.test.ts): saldobalansen and leverantörsreskontran, with the report hooks as they
 * are and the network answered here.
 */

vi.mock("@/lib/browser/api-auth", () => ({
  withApiAuth: async (_url: string, init: RequestInit) => init,
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useAccounts: () => ({ accounts: [] }),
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
vi.mock("@/components/reports/TrialBalanceChart", () => ({
  TrialBalanceChart: ({ rows }: { rows: unknown[] }) => (
    <div data-testid="chart">{rows.length}</div>
  ),
}));
vi.mock("@/components/kpi/KPIFreshness", () => ({
  KPIFreshness: () => <div>färskhet</div>,
}));

/** Answers by the path after /reports/, given the query. */
let answers: Record<string, unknown>;
const fetchMock = vi.fn(
  async (input: string | Request, _init?: RequestInit) => {
    const url = new URL(typeof input === "string" ? input : input.url);
    const answer = answers[url.pathname.replace("/reports/", "")];
    return answer === undefined
      ? new Response(
          JSON.stringify({ error: { code: "X", message: "Det gick inte." } }),
          { status: 500 },
        )
      : new Response(JSON.stringify(answer), { status: 200 });
  },
);
const fetched = (path: string) =>
  fetchMock.mock.calls
    .map(([input]) => new URL(typeof input === "string" ? input : input.url))
    .filter((url) => url.pathname === `/reports/${path}`)
    .map((url) => Object.fromEntries(url.searchParams));

beforeEach(() => {
  answers = {};
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const show = (element: ReactElement) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{element}</TooltipProvider>
    </IntlProvider>,
  );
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
const expand = (index = 0) =>
  fireEvent.click(
    screen.getAllByRole("button", { name: "Visa verifikat" })[
      index
    ] as HTMLElement,
  );
const SOURCES = {
  data: {
    lines: [
      {
        journal_entry_id: "je1",
        voucher_series: "A",
        voucher_number: 7,
        date: "2026-03-04",
        description: "Hyra mars",
        debit: 300,
        credit: 0,
      },
    ],
    next_cursor: null,
  },
};

describe("TrialBalanceView", () => {
  const drilldown = {
    href: (account: string) => `/reports/huvudbok?account=${account}`,
    navigate: vi.fn(),
  };
  const RANGE = { fromDate: "2026-03-01", toDate: "2026-03-31" };
  const row = (
    number: string,
    [od, oc, pd, pc, cd, cc]: [number, number, number, number, number, number],
  ): TrialBalanceRow => ({
    account_number: number,
    account_name: `Konto ${number}`,
    account_class: Number(number[0]),
    opening_debit: od,
    opening_credit: oc,
    period_debit: pd,
    period_credit: pc,
    closing_debit: cd,
    closing_credit: cc,
  });
  const report = (extra: object = {}) => ({
    data: {
      rows: [
        row("1930", [1000, 0, 100, 400, 700, 0]),
        row("2440", [0, 1000, 0, 0.1, 0, 1000.1]),
        row("3001", [0, 0, 50, 0, 50, 0]),
        row("5010", [0, 0, 300, 0, 300, 0]),
      ],
      totalDebit: 1050,
      totalCredit: 1000.1,
      isBalanced: true,
      ...extra,
    },
    data_status: {},
  });
  const view = () => (
    <TrialBalanceView periodId="p" dateRange={RANGE} drilldown={drilldown} />
  );

  it("signs each saldo by the account's normal side, for the window it asked for", async () => {
    answers["trial-balance"] = report();
    show(view());
    await screen.findByText("Konto 1930");
    expect(rows()).toEqual([
      "|1930|Konto 1930|1 000,00|-300,00|700,00",
      "|2440|Konto 2440|1 000,00|0,10|1 000,10",
      "|3001|Konto 3001||-50,00|-50,00",
      "|5010|Konto 5010||300,00|300,00",
    ]);
    expect(fetched("trial-balance")).toEqual([
      { period_id: "p", from_date: "2026-03-01", to_date: "2026-03-31" },
    ]);
    expect(href("xlsx")).toMatch(
      /\/reports\/trial-balance\/xlsx\?period_id=p&from_date=2026-03-01&to_date=2026-03-31$/,
    );
    expect(text()).toContain("Balanserad");
    expect(text()).toContain("färskhet");
    expect((await screen.findByTestId("chart")).textContent).toBe("4");
  });

  it("shows debet and kredit with their sums in Detaljerad, and says when they differ", async () => {
    answers["trial-balance"] = report({ isBalanced: false });
    show(view());
    fireEvent.click(await screen.findByText("Detaljerad"));
    expect(rows()).toEqual([
      "|1930|Konto 1930|100,00|400,00|700,00|",
      "|2440|Konto 2440||0,10||1 000,10",
      "|3001|Konto 3001|50,00||50,00|",
      "|5010|Konto 5010|300,00||300,00|",
    ]);
    expect(rows("tfoot tr")).toEqual([
      "|Summa|450,00|400,10|1 050,00|1 000,10",
    ]);
    screen.getByText("Ej balanserad");
  });

  it("drills into the account from its name cell, and unfolds the window's verifikat once", async () => {
    answers["trial-balance"] = report();
    answers["trial-balance/account/5010/sources"] = SOURCES;
    show(view());
    await screen.findByText("Konto 5010");
    expect(href("Konto 5010")).toBe("/reports/huvudbok?account=5010");
    fireEvent.click(
      screen.getByText("Konto 5010").closest("td") as HTMLElement,
    );
    expect(drilldown.navigate).toHaveBeenCalledWith(
      "/reports/huvudbok?account=5010",
    );

    expand(3);
    await screen.findByText("Hyra mars");
    expect(href("A7")).toBe("/bookkeeping/je1");
    fireEvent.click(screen.getByRole("button", { name: "Dölj verifikat" }));
    expect(screen.queryByText("Hyra mars")).toBeNull();
    expand(3);
    await screen.findByText("Hyra mars");
    expect(fetched("trial-balance/account/5010/sources")).toEqual([
      {
        fiscal_period_id: "p",
        from_date: "2026-03-01",
        to_date: "2026-03-31",
      },
    ]);
    expect(drilldown.navigate).toHaveBeenCalledOnce();
  });

  it("says why an account's verifikat did not load", async () => {
    answers["trial-balance"] = report();
    show(view());
    await screen.findByText("Konto 1930");
    expand();
    await screen.findByText("Det gick inte.");
  });

  it("says when the period is empty, and offers a failed read again", async () => {
    show(view());
    await screen.findByText("Det gick inte.");
    answers["trial-balance"] = report({ rows: [] });
    fireEvent.click(await screen.findByRole("button", { name: "Försök igen" }));
    await screen.findByText("Inga verifikationer i perioden");
  });
});

describe("SupplierLedgerView", () => {
  const entry = (id: string, extra: object = {}) => ({
    supplier_id: id,
    supplier_name: `Leverantör ${id}`,
    current: 1000,
    days_1_30: 500,
    days_31_60: 0,
    days_61_90: 0,
    days_90_plus: 0,
    total_outstanding: 1500,
    ...extra,
  });
  const ledger = {
    entries: [
      entry("a/1"),
      entry("b", {
        current: -200,
        days_1_30: 0,
        days_90_plus: 700,
        total_outstanding: 500,
      }),
    ],
    total_outstanding: 2000,
    total_current: 800,
    total_overdue: 1200,
    unpaid_count: 4,
    unconverted_fx_count: 1,
  };
  const reconciliation = {
    supplier_ledger_total: 2000,
    as_of_date: "2026-06-30",
    account_2440_balance: 2500,
    difference: -500,
    is_reconciled: false,
    unconverted_fx_count: 2,
  };

  it("ages each supplier with a sum per bucket, as of today in Stockholm", async () => {
    vi.useFakeTimers({
      now: new Date("2026-06-29T22:30:00Z"),
      toFake: ["Date"],
    });
    answers["supplier-ledger"] = { data: { ledger, reconciliation: null } };
    show(<SupplierLedgerView periodId="p" />);
    await screen.findByText("Leverantör b");
    expect(fetched("supplier-ledger")).toEqual([
      { period_id: "p", as_of_date: "2026-06-30" },
    ]);
    expect(rows()).toEqual([
      "|Leverantör a/1|1 000,00|500,00||||1 500,00",
      "|Leverantör b|-200,00||||700,00|500,00",
    ]);
    expect(rows("tfoot tr")).toEqual([
      "|Summa|800,00|500,00|0,00|0,00|700,00|2 000,00",
    ]);
    expect(text()).toContain("Totalt utestående2 000,00 kr4 fakturor");
    expect(text()).toContain("Ej förfallet800,00 kr");
    expect(text()).toContain("Förfallet1 200,00 kr");
    expect(text()).toContain(
      "1 faktura i utländsk valuta utan växelkurs är inte med i totalen.",
    );
    expect(text()).not.toContain("Avstämning mot");
  });

  it("unfolds a supplier on its invoices' verifikat, or the reason they did not load", async () => {
    answers["supplier-ledger"] = { data: { ledger, reconciliation: null } };
    answers["supplier-ledger/supplier/a%2F1/invoices"] = SOURCES;
    show(<SupplierLedgerView periodId="p" />);
    await screen.findByText("Leverantör b");
    expand(1);
    await screen.findByText("Det gick inte.");
    expand(0);
    await screen.findByText("Hyra mars");
    expect(href("A7")).toBe("/bookkeeping/je1");
  });

  it("sets the reskontra against 2440, and names the difference", async () => {
    answers["supplier-ledger"] = { data: { ledger, reconciliation } };
    const first = show(<SupplierLedgerView periodId="p" />);
    await screen.findByText("Ej avstämd - kontrollera bokföring");
    expect(text()).toContain("Avstämning mot 2440");
    expect(text()).toContain(
      "Leverantörsreskontra (summa utestående) 2026-06-302 000,00 kr",
    );
    expect(text()).toContain("2440 saldo (huvudbok)2 500,00 kr");
    expect(text()).toContain("Differens-500,00 kr");
    expect(text()).toContain(
      "2 leverantörsfaktura i utländsk valuta saknar växelkurs",
    );
    first.unmount();

    answers["supplier-ledger"] = {
      data: {
        ledger: { ...ledger, entries: [], unconverted_fx_count: 0 },
        reconciliation: {
          ...reconciliation,
          is_reconciled: true,
          unconverted_fx_count: 0,
        },
      },
    };
    show(<SupplierLedgerView periodId="p" />);
    await screen.findByText("Avstämd");
    expect(text()).not.toContain("växelkurs");
    expect(text()).not.toContain("Ålderfördelning per leverantör");
  });

  it("asks and exports for the date in the field, also after a refusal", async () => {
    show(<SupplierLedgerView periodId="p" />);
    await screen.findByText("Det gick inte.");
    answers["supplier-ledger"] = { data: { ledger, reconciliation } };
    fireEvent.change(screen.getByLabelText("Per datum"), {
      target: { value: "2026-03-31" },
    });
    await screen.findByText("Leverantör b");
    expect(fetched("supplier-ledger").at(-1)?.as_of_date).toBe("2026-03-31");
    expect(href("xlsx")).toMatch(
      /\/reports\/supplier-ledger\/xlsx\?as_of_date=2026-03-31$/,
    );
  });

  it("says when there is no reskontra", async () => {
    answers["supplier-ledger"] = { data: {} };
    show(<SupplierLedgerView periodId="p" />);
    await screen.findByText("Ingen leverantörsreskontra");
  });
});
