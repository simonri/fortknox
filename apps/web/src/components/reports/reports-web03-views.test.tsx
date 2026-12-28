// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { AnchorHTMLAttributes, ReactElement, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DateRangeValue } from "@/components/common/ReportDateRange";
import type { INK2Declaration } from "@/lib/reports/ink2/types";
import sv from "@/messages/sv.json";
import type { FiscalPeriod } from "@/types";
import { BehandlingshistorikView } from "./BehandlingshistorikView";
import { BokslutsbilagorView } from "./BokslutsbilagorView";
import { DeclarationRutaRow, formatWholeKronor } from "./DeclarationRutaRow";
import { FocusedReport } from "./FocusedReport";
import { INK2DeclarationView } from "./INK2DeclarationView";
import { IncomeExpenseChart } from "./IncomeExpenseChart";
import { LonejournalView } from "./LonejournalView";

/**
 * reports.web.03 part 1 (no Accounted test renders these components): the report shell with the views it opens, the
 * INK2 page and its declaration rows, behandlingshistoriken, bokslutsbilagorna, lönejournalen and the month chart.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const downloadFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/browser/download-file", () => ({
  downloadFile,
  RENDERED_DOWNLOAD_TIMEOUT_MS: 60_000,
}));
vi.mock("@/lib/api-base-url", () => ({
  apiUrl: (path: string) => `api:${path}`,
}));
const push = vi.hoisted(() => vi.fn());
vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ push }),
}));
vi.mock("@/lib/navigation/use-search-params", () => ({
  useSearchParams: () => new URLSearchParams(window.location.search),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: (props: AnchorHTMLAttributes<HTMLAnchorElement>) => <a {...props} />,
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("./ReportExportMenu", () => ({
  REPORT_TOOLBAR_SLOT_ID: "report-toolbar-end",
  ReportExportMenu: ({
    items = [],
    children,
  }: {
    items?: { format: string; href: string }[];
    children?: ReactNode;
  }) => (
    <div>
      {children}
      {items.map((item) => (
        <a key={item.format} href={item.href}>
          {item.format}
        </a>
      ))}
    </div>
  ),
}));

const state = vi.hoisted(() => ({
  entityType: "aktiebolag",
  scope: null as unknown,
  setPeriodId: vi.fn(),
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({
    role: "owner",
    company: {
      id: "c1",
      name: "Testbolaget AB",
      org_number: "5566778899",
      entity_type: state.entityType,
    },
  }),
}));
vi.mock("@/components/providers/FiscalScopeProvider", () => ({
  useFiscalScope: () => state.scope,
}));
vi.mock("@/components/ui/account-number", () => ({
  AccountNumber: ({ number }: { number: string }) => <span>{number}</span>,
}));
vi.mock("./DimensionFilter", () => ({ DimensionFilter: () => null }));
vi.mock("./BudgetPicker", () => ({
  BudgetPicker: () => <div>budgetväljare</div>,
}));
const views = vi.hoisted(() => {
  const seen = {
    props: {} as Record<string, any>,
    windows: [] as string[],
    /** A report view that records what FocusedReport hands it. */
    recorded: (name: string) => (props: Record<string, any>) => {
      seen.props[name] = props;
      seen.windows.push(`${props.periodId} ${props.dateRange?.fromDate}`);
      return <div data-testid={name} />;
    },
  };
  return seen;
});
vi.mock("./lazy-views/DimensionCrossView", () => ({
  default: views.recorded("DimensionCrossView"),
}));
vi.mock("./INK3UnderlagView", () => ({
  INK3UnderlagView: views.recorded("INK3UnderlagView"),
}));
vi.mock("./OssUnderlagView", () => ({
  OssUnderlagView: views.recorded("OssUnderlagView"),
}));
vi.mock("./lazy-views/VatDeclarationView", () => ({
  default: views.recorded("VatDeclarationView"),
}));
vi.mock("./lazy-views/GeneralLedgerView", () => ({
  default: views.recorded("GeneralLedgerView"),
}));
vi.mock("./lazy-views/TrialBalanceView", () => ({
  default: views.recorded("TrialBalanceView"),
}));
vi.mock("./lazy-views/ResultatrapportView", () => ({
  default: views.recorded("ResultatrapportView"),
}));
vi.mock("./NEDeclarationView", () => ({
  NEDeclarationView: views.recorded("NEDeclarationView"),
}));

const Y2025 = {
  id: "p2025",
  period_start: "2025-01-01",
  period_end: "2025-12-31",
} as FiscalPeriod;
const Y2024 = {
  id: "p2024",
  period_start: "2024-01-01",
  period_end: "2024-12-31",
} as FiscalPeriod;

function scopeOn(period: FiscalPeriod | null, ready = true) {
  state.scope = {
    period,
    periodId: period?.id ?? null,
    periods: [Y2025, Y2024],
    ready,
    setPeriodId: state.setPeriodId,
  };
}

const wrap = (element: ReactElement) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    <TooltipProvider>{element}</TooltipProvider>
  </IntlProvider>
);
const show = (element: ReactElement) => render(wrap(element));
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const plain = (text: string | null) =>
  (text ?? "").replace(/\s/g, " ").replace(/\u2212/g, "-");
const row = (text: string) =>
  screen
    .getAllByRole("row")
    .map((r) => plain(r.textContent))
    .find((r) => r.includes(text));
const sent = () => apiFetch.mock.calls.map(([url]) => url as string);

beforeEach(() => {
  state.entityType = "aktiebolag";
  scopeOn(Y2025);
  views.props = {};
  views.windows = [];
  window.localStorage.clear();
  window.history.replaceState(null, "", "/reports/x");
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  apiFetch.mockReset();
});

const shell = (slug: string) =>
  show(
    <FocusedReport
      slug={slug}
      initialPeriods={[Y2025, Y2024]}
      initialCompanyId="c1"
    />,
  );

describe("FocusedReport", () => {
  it("opens a menu report under its menu name, with its window in the URL and in the huvudbok link", async () => {
    window.history.replaceState(
      { key: "k" },
      "",
      "/reports/resultatrapport?from_date=2025-02-01&to_date=2025-03-15&dim_no=6&dim_code=P1",
    );
    shell("resultatrapport");
    await screen.findByTestId("ResultatrapportView");
    const props = () => views.props.ResultatrapportView;
    await waitFor(() =>
      expect(props().dateRange).toEqual({
        fromDate: "2025-02-01",
        toDate: "2025-03-15",
      }),
    );
    expect(props()).toMatchObject({
      periodId: "p2025",
      dimensionFilter: { dimNo: "6", code: "P1" },
      budgetId: null,
    });
    const heading = screen.getByRole("heading", { level: 1 });
    expect(within(heading).getByText("Resultat")).toBeTruthy();
    expect(within(heading).getByText("Resultatrapport")).toBeTruthy();
    expect(screen.queryByText("Fler rapporter")).toBeNull();
    expect(screen.getByText("budgetväljare")).toBeTruthy();
    expect(document.getElementById("report-toolbar-end")).toBeTruthy();

    const href = props().drilldown.href("3001");
    expect(href).toBe(
      "/reports/huvudbok?account=3001&from_date=2025-02-01&to_date=2025-03-15&dim_no=6&dim_code=P1",
    );
    props().drilldown.navigate(href);
    expect(push).toHaveBeenCalledWith(href);
    // The router counts its history in the entry's state.
    expect(window.history.state).toEqual({ key: "k" });
  });

  it("writes the shown window over the URL and keeps its other parameters", async () => {
    window.history.replaceState(
      { key: "k" },
      "",
      "/reports/huvudbok?account=1930",
    );
    window.localStorage.setItem(
      "Accounted:report-range-preset:c1",
      JSON.stringify({ preset: "full" }),
    );
    shell("huvudbok");
    await screen.findByTestId("GeneralLedgerView");
    expect(views.props.GeneralLedgerView.initialAccountFilter).toBe("1930");
    const params = new URLSearchParams(window.location.search);
    expect(params.get("account")).toBe("1930");
    expect(params.get("from_date")).toMatch(/^2025-/);
    expect(params.get("to_date")).toMatch(/^2025-/);
    expect(window.history.state).toEqual({ key: "k" });
  });

  it("opens on the year the URL's window lies in, and the sidebar follows once", async () => {
    window.history.replaceState(
      null,
      "",
      "/reports/trial-balance?from_date=2024-04-01&to_date=2024-06-30",
    );
    scopeOn(null, false);
    const element = () => (
      <FocusedReport
        slug="trial-balance"
        initialPeriods={[Y2025, Y2024]}
        initialCompanyId="c1"
      />
    );
    const { rerender } = show(element());
    expect(state.setPeriodId).not.toHaveBeenCalled();
    // The provider takes the choice in the same update.
    state.setPeriodId.mockImplementationOnce(() => scopeOn(Y2024));
    scopeOn(Y2025);
    rerender(wrap(element()));
    await waitFor(() =>
      expect(state.setPeriodId).toHaveBeenCalledWith("p2024"),
    );
    await screen.findByTestId("TrialBalanceView");
    expect(views.props.TrialBalanceView).toMatchObject({
      periodId: "p2024",
      dateRange: { fromDate: "2024-04-01", toDate: "2024-06-30" },
    });
    expect(state.setPeriodId).toHaveBeenCalledTimes(1);
  });

  it("starts another year without the last one's window", async () => {
    window.history.replaceState(
      null,
      "",
      "/reports/trial-balance?from_date=2025-02-01&to_date=2025-03-15",
    );
    const { rerender } = shell("trial-balance");
    await waitFor(() =>
      expect(views.props.TrialBalanceView?.dateRange.fromDate).toBe(
        "2025-02-01",
      ),
    );
    scopeOn(Y2024);
    rerender(
      wrap(
        <FocusedReport
          slug="trial-balance"
          initialPeriods={[Y2025, Y2024]}
          initialCompanyId="c1"
        />,
      ),
    );
    await waitFor(() =>
      expect(views.props.TrialBalanceView.periodId).toBe("p2024"),
    );
    // Never a request for the new year with the old one's dates.
    expect(
      views.windows.filter((window) => /^p2024 2025/.test(window)),
    ).toEqual([]);
  });

  it.each([
    ["trial-balance", "Fler rapporter", "/reports"],
    ["ink2-declaration", "Bokslut", "/bookkeeping/year-end"],
  ])("puts %s under %s", async (slug, parent, href) => {
    apiFetch.mockReturnValue(new Promise(() => {}));
    shell(slug);
    expect(
      (await screen.findByRole("link", { name: parent })).getAttribute("href"),
    ).toBe(href);
  });

  it.each([
    ["ink2-declaration", "enskild_firma"],
    ["ne-declaration", "aktiebolag"],
    ["ink3-declaration", "aktiebolag"],
  ])("says that %s is not filed by %s", async (slug, entityType) => {
    state.entityType = entityType;
    shell(slug);
    expect(
      screen.getByText("Den här deklarationen gäller inte för ert företag"),
    ).toBeTruthy();
    expect(sent()).toEqual([]);
  });

  it("opens the NE-bilaga for an enskild firma", async () => {
    state.entityType = "enskild_firma";
    shell("ne-declaration");
    await screen.findByTestId("NEDeclarationView");
    expect(views.props.NEDeclarationView).toEqual({ periodId: "p2025" });
  });

  it("opens the INK3 underlag for an ideell förening", async () => {
    state.entityType = "ideell_forening";
    shell("ink3-declaration");
    await screen.findByTestId("INK3UnderlagView");
    expect(views.props.INK3UnderlagView).toEqual({ periodId: "p2025" });
  });

  it("opens the OSS underlag, which picks its own quarter", async () => {
    shell("oss-underlag");
    await screen.findByTestId("OssUnderlagView");
    expect(views.props.OssUnderlagView).toEqual({});
  });

  it("hands the dimension cross the year and its window", async () => {
    shell("dimension-cross");
    await screen.findByTestId("DimensionCrossView");
    expect(views.props.DimensionCrossView).toMatchObject({
      periodId: "p2025",
      dateRange: expect.objectContaining({ fromDate: expect.anything() }),
    });
  });

  it("leaves the top bar to Moms, which needs no fiscal year", async () => {
    scopeOn(null, false);
    shell("vat-declaration");
    await screen.findByTestId("VatDeclarationView");
    expect(views.props.VatDeclarationView).toEqual({ pageTitle: "Moms" });
    expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
  });

  it("offers a first fiscal year to a company without one", () => {
    scopeOn(null);
    shell("trial-balance");
    expect(screen.queryByTestId("TrialBalanceView")).toBeNull();
    expect(document.querySelector("[aria-busy]")).toBeNull();
    cleanup();
    scopeOn(null, false);
    shell("trial-balance");
    expect(document.querySelector("[aria-busy]")).toBeTruthy();
  });
});

describe("DeclarationRutaRow", () => {
  const table = (element: ReactElement) =>
    show(
      <table>
        <tbody>{element}</tbody>
      </table>,
    );

  it("drops the öre as the filed file does, and never shows -0", () => {
    expect(plain(formatWholeKronor(1234.99))).toBe("1 234 kr");
    expect(plain(formatWholeKronor(-1234.99))).toBe("-1 234 kr");
    expect(plain(formatWholeKronor(-0.3))).toBe("0 kr");
  });

  it("hides an empty row unless asked, and opens its accounts from the button once", () => {
    table(<DeclarationRutaRow code="4.1" label="Resultat" amount={0} />);
    expect(screen.queryByText("4.1")).toBeNull();
    cleanup();
    table(
      <DeclarationRutaRow
        code="4.1"
        label="Resultat"
        amount={0}
        hideWhenZero={false}
      />,
    );
    expect(row("4.1")).toBe("4.1Resultat0 kr");
    cleanup();
    table(
      <DeclarationRutaRow
        code="7410"
        label="Nettoomsättning"
        amount={1200.7}
        accounts={[
          { accountNumber: "3001", accountName: "Försäljning", amount: 1200.7 },
        ]}
      />,
    );
    expect(screen.queryByText("Försäljning")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Visa konton för 7410" }),
    );
    expect(screen.getByText("Försäljning")).toBeTruthy();
    expect(
      screen
        .getByRole("button", { name: "Dölj konton för 7410" })
        .getAttribute("aria-expanded"),
    ).toBe("true");
    fireEvent.click(screen.getByText("Nettoomsättning"));
    expect(screen.queryByText("Försäljning")).toBeNull();
  });
});

/** Every code answers 0 unless given. */
const rutor = (values: Record<string, number>) =>
  new Proxy(values, {
    get: (target, key) => target[key as string] ?? 0,
  });

function ink2(overrides: Partial<INK2Declaration> = {}) {
  return {
    ink2r: { "7251": 1500, "7410": 9000 },
    ink2: {},
    ink2s: { "7650": 800, "7651": 200, "7670": 1000 },
    breakdown: {},
    totals: {
      totalAssets: 1500.6,
      totalEquityLiabilities: 1500.6,
      operatingResult: -40,
      aretsResultat: 800,
    },
    warnings: [],
    sruBlockers: [],
    ...overrides,
  } as unknown as INK2Declaration;
}

/** The API answers every field; the view reads this as if it had parsed them. */
const ink2Response = (declaration: INK2Declaration) =>
  ({
    ok: true,
    json: async () => ({
      data: {
        ...declaration,
        ink2r: rutor(declaration.ink2r as never),
        ink2: rutor(declaration.ink2 as never),
        ink2s: rutor(declaration.ink2s as never),
      },
    }),
  }) as Response;

describe("INK2DeclarationView", () => {
  it("shows the filled rutor, the totals and the one INK2S result row", async () => {
    apiFetch.mockResolvedValue(ink2Response(ink2()));
    show(<INK2DeclarationView periodId="p1" />);
    await screen.findByText("Summa tillgångar");
    expect(sent()).toEqual(["/reports/ink2?period_id=p1"]);
    expect(row("7251")).toContain("1 500 kr");
    expect(row("7281")).toBeUndefined();
    expect(row("Summa tillgångar")).toBe("Summa tillgångar1 500 kr");
    expect(row("Rörelseresultat")).toContain("-40 kr");
    expect(row("Årets resultat (vinst)")).toContain("800 kr");
    expect(row("Årets resultat (förlust)")).toBeUndefined();
    expect(row("Skatt på årets resultat")).toContain("4.3a");
    expect(row("Överskott (punkt 1.1)")).toContain("1 000 kr");
  });

  it("shows both result rows of a zero year, and the underskott", async () => {
    apiFetch.mockResolvedValue(
      ink2Response(ink2({ ink2s: { "7770": 300 } as never })),
    );
    show(<INK2DeclarationView periodId="p1" />);
    await screen.findByText("Årets resultat (vinst)");
    expect(row("Årets resultat (förlust)")).toContain("0 kr");
    expect(row("Underskott (punkt 1.2)")).toContain("300 kr");
  });

  it("downloads the SRU files, and says why one was not made", async () => {
    apiFetch.mockResolvedValue(ink2Response(ink2()));
    downloadFile.mockResolvedValueOnce({
      ok: false,
      reason: "server",
      message: "Servern säger nej",
    });
    show(<INK2DeclarationView periodId="p1" />);
    const button = await screen.findByRole("button", {
      name: /Ladda ner SRU-filer/,
    });
    await act(async () => fireEvent.click(button));
    expect(downloadFile).toHaveBeenCalledWith({
      url: "api:/reports/ink2?period_id=p1&format=sru",
      filename: "INK2_SRU.zip",
      preferServerFilename: true,
      timeoutMs: 60_000,
    });
    expect(screen.getByRole("alert").textContent).toBe("Servern säger nej");
    downloadFile.mockResolvedValueOnce({ ok: false, reason: "network" });
    await act(async () => fireEvent.click(button));
    expect(screen.getByRole("alert").textContent).toBe(
      "Kunde inte ladda ner SRU-filer",
    );
  });

  it("makes no file of a declaration that does not tie to the books", async () => {
    apiFetch.mockResolvedValue(
      ink2Response(
        ink2({ warnings: ["Balansen går inte ihop"], sruBlockers: ["x"] }),
      ),
    );
    show(<INK2DeclarationView periodId="p1" />);
    const button = await screen.findByRole("button", {
      name: /Ladda ner SRU-filer/,
    });
    expect(button.hasAttribute("disabled")).toBe(true);
    expect(screen.getByText("1 varning")).toBeTruthy();
    expect(screen.getByText("Balansen går inte ihop")).toBeTruthy();
  });

  it("shows the year asked for last, and asks again after a failure", async () => {
    let first: (r: Response) => void = () => {};
    apiFetch.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        first = resolve;
      }),
    );
    apiFetch.mockRejectedValueOnce(new Error("nät"));
    apiFetch.mockResolvedValueOnce(ink2Response(ink2()));
    const { rerender } = show(<INK2DeclarationView periodId="p1" />);
    rerender(wrap(<INK2DeclarationView periodId="p2" />));
    await screen.findByText("Kunde inte hämta INK2-deklaration");
    await act(async () => first(ink2Response(ink2())));
    expect(screen.queryByText("Summa tillgångar")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByText("Summa tillgångar");
    expect(sent().at(-1)).toBe("/reports/ink2?period_id=p2");
  });
});

describe("BehandlingshistorikView", () => {
  const range: DateRangeValue = {
    fromDate: "2025-01-01",
    toDate: "2025-01-31",
  };
  const event = (id: string, category: string, extra: object = {}) => ({
    id,
    occurred_at: "2025-01-10T08:00:00Z",
    category,
    event: `händelse ${id}`,
    object: null,
    actor: { type: "user", label: "Anna" },
    details: [],
    ...extra,
  });
  const report = {
    total_events: 2,
    by_category: { verifikation: 1, kontoplan: 1 },
    range: { from: "2025-01-01", to: "2025-01-31" },
    app_version: "1.2",
    events: [
      event("1", "verifikation", {
        object: "A12",
        verified: { label: "db-roll" },
        details: ["Belopp ändrat"],
      }),
      event("2", "kontoplan"),
    ],
  };

  it("lists the events of the window, filters by category and exports the same window", async () => {
    apiFetch.mockResolvedValue(json({ data: report }));
    show(<BehandlingshistorikView periodId="p1" dateRange={range} />);
    await screen.findByText("händelse 1");
    const query = "period_id=p1&from_date=2025-01-01&to_date=2025-01-31";
    expect(sent()).toEqual([`/reports/behandlingshistorik?${query}`]);
    for (const format of ["pdf", "xlsx", "csv"])
      expect(screen.getByText(format).getAttribute("href")).toBe(
        `api:/reports/behandlingshistorik?${query}&format=${format}`,
      );
    expect(row("händelse 1")).toContain("A12");
    expect(row("händelse 1")).toContain("Verifierat av databasen: db-roll");
    expect(row("händelse 1")).toContain("Belopp ändrat");
    expect(
      screen.getByText(
        "2 händelser · 2025-01-01 till 2025-01-31 · Programversion: 1.2",
      ),
    ).toBeTruthy();
    // A category without events has no choice.
    expect(screen.queryByText("Import")).toBeNull();
    fireEvent.click(screen.getByText("Kontoplan"));
    expect(screen.queryByText("händelse 1")).toBeNull();
    expect(screen.getByText("händelse 2")).toBeTruthy();
  });

  it("says so when the window is empty, and asks again after a failure", async () => {
    apiFetch.mockRejectedValueOnce(new Error("nät"));
    apiFetch.mockResolvedValueOnce(
      json({ data: { ...report, total_events: 0, events: [] } }),
    );
    show(<BehandlingshistorikView periodId="p1" dateRange={range} />);
    await screen.findByText("Kunde inte hämta behandlingshistoriken");
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByText("Inga händelser i perioden");
  });
});

describe("BokslutsbilagorView", () => {
  const account = (extra: object) => ({
    account_key: "1930",
    account_number: "1930",
    name: "Företagskonto",
    external_label_sv: "Kontoutdrag",
    external_label_en: "Bank statement",
    closing_balance: 100,
    external_balance: null,
    difference: null,
    signoff: null,
    attachments: [],
    ...extra,
  });

  it("shows each account's booked, underlag, difference, sign-off and live files", async () => {
    apiFetch.mockResolvedValue(
      json({
        data: {
          period: { end: "2025-12-31" },
          summary: { accounts: 2, signed_on_balansdag: 1, attachments: 1 },
          checklist: { summary: { done: 3, not_applicable: 2, total: 9 } },
          accounts: [
            account({
              external_balance: 90,
              difference: 10,
              attachments: [{ removed_at: null }, { removed_at: "2026-01-01" }],
              signoff: {
                on_balansdag: true,
                signed_by_label: "Anna",
                signed_at: "2026-01-15",
              },
            }),
            account({
              account_key: "1510:x",
              account_number: "1510",
              signoff: {
                on_balansdag: false,
                signed_by_label: "Bo",
                signed_at: "2026-01-15",
                through_date: "2025-11-30",
              },
            }),
          ],
        },
      }),
    );
    show(<BokslutsbilagorView periodId="p 1" />);
    await screen.findByText("1510");
    expect(sent()).toEqual(["/reports/bokslutsbilagor?period_id=p%201"]);
    expect(screen.getByText("pdf").getAttribute("href")).toBe(
      "api:/reports/bokslutsbilagor?period_id=p%201&format=pdf",
    );
    expect(screen.getByText(/checklista 5 av 9/)).toBeTruthy();
    expect(row("1930")).toMatch(/Kontoutdrag100 kr90 kr10 kr.*Anna.*1$/);
    expect(row("1510")).toContain("100 kr--");
    expect(row("1510")).toContain("(Bo), inte balansdagen");
    expect(screen.getByText("1510").closest("a")?.getAttribute("href")).toBe(
      "/reconciliation?account=1510%3Ax",
    );
  });

  it("sends an empty pärm to Avstämning, and asks again after a failure", async () => {
    apiFetch.mockRejectedValueOnce(new Error("nät"));
    apiFetch.mockResolvedValueOnce(json({ data: { accounts: [] } }));
    show(<BokslutsbilagorView periodId="p1" />);
    await screen.findByText("Kunde inte hämta bokslutsbilagorna.");
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByText("Inga balanskonton ännu");
  });
});

describe("LonejournalView", () => {
  const figures = {
    grossSalary: 30000,
    taxWithheld: 7000,
    netSalary: 23000,
    avgifterAmount: 9426,
    vacationAccrual: 3600,
    totalEmployerCost: 43026,
  };
  const employee = (extra: object) => ({
    employeeId: "e1",
    employeeName: "Anna",
    employmentType: "employee",
    personnelCategory: "tjansteman",
    periodYear: 2025,
    periodMonth: 3,
    ...figures,
    ...extra,
  });

  it("lists the runs by employee with the group block only for several groups", async () => {
    const report = {
      rows: [
        employee({}),
        employee({
          employeeName: "Bo",
          employmentType: "board_member",
          personnelCategory: null,
        }),
        employee({
          employeeName: "Cia",
          employmentType: "company_owner",
          personnelCategory: null,
        }),
      ],
      totals: figures,
      groupTotals: [
        { group: "tjansteman", employeeCount: 1, ...figures },
        { group: "board_member", employeeCount: 1, ...figures },
      ],
    };
    apiFetch.mockImplementation(async () => json({ data: report }));
    show(<LonejournalView />);
    await screen.findByText("Anna");
    const year = new Date().getFullYear();
    const query = `year=${year}&month_from=1&month_to=12`;
    expect(sent()).toEqual([`/reports/salary-journal?${query}`]);
    expect(screen.getByText("xlsx").getAttribute("href")).toBe(
      `api:/reports/salary-journal/xlsx?${query}`,
    );
    expect(row("Anna")).toContain("Tjänsteman2025-03");
    expect(row("Bo")).toContain("Styrelseledamot");
    expect(row("Cia")).toContain("Företagsledare");
    expect(row("Tjänstemän")).toContain("Tjänstemän1");
    cleanup();
    report.groupTotals.pop();
    show(<LonejournalView />);
    await screen.findByText("Anna");
    expect(screen.queryByText("Tjänstemän")).toBeNull();
  });

  it("links an empty year to Löner, and asks again after a failure", async () => {
    apiFetch.mockRejectedValueOnce(new Error("nät"));
    apiFetch.mockResolvedValueOnce(
      json({ data: { rows: [], groupTotals: [] } }),
    );
    show(<LonejournalView />);
    await screen.findByText("Kunde inte hämta lönejournalen.");
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByText("Inga bokförda lönekörningar för perioden.");
  });
});

describe("IncomeExpenseChart", () => {
  it("draws nothing without months", () => {
    const { container } = show(<IncomeExpenseChart months={[]} />);
    expect(container.textContent).toBe("");
    cleanup();
    show(
      <IncomeExpenseChart
        months={[{ label: "jan", income: 10, expenses: 5 }]}
      />,
    );
    expect(screen.getByText("Intäkter vs Kostnader per månad")).toBeTruthy();
  });
});
