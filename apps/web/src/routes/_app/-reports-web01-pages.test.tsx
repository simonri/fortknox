// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { AnchorHTMLAttributes, ComponentType, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  KASSAFLODESANALYS_LAYOUT,
  type KassaflodesanalysYear,
} from "@/lib/reports/kassaflodesanalys-layout";
import {
  getDefaultPreferences,
  KPI_DEFINITIONS,
} from "@/lib/reports/kpi-definitions";
import sv from "@/messages/sv.json";
import { Route as KpiRoute } from "@/routes/_app/kpi";
import { Route as SlugRoute } from "@/routes/_app/reports/$slug";
import { Route as ReportsRoute } from "@/routes/_app/reports/index";
import { Route as CashFlowRoute } from "@/routes/_app/reports/kassaflodesanalys";

/**
 * reports.web.01 (no Accounted test renders these pages): Nyckeltal against its report and layout reads, the report
 * catalog's destinations, the slug route's redirects, and the kassaflödesanalys with its PDF.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const loadKPIPreferences = vi.hoisted(() => vi.fn());
vi.mock("@/components/kpi/load-preferences", () => ({ loadKPIPreferences }));
const saveKPIPreferences = vi.hoisted(() => vi.fn());
vi.mock("@/components/kpi/save-preferences", () => ({ saveKPIPreferences }));
const downloadFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/browser/download-file", () => ({ downloadFile }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const router = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  refresh: vi.fn(),
}));
vi.mock("@/lib/navigation/app-router", () => ({ useAppRouter: () => router }));

const state = vi.hoisted(() => ({
  periodId: "p1" as string | null,
  periodsLoading: false,
  employees: [] as { id: string }[],
  slug: "resultatrapport",
}));
const COMPANY = vi.hoisted(() => ({
  role: "owner",
  company: {
    id: "c1",
    name: "Testbolaget AB",
    org_number: "5566778899",
    entity_type: "aktiebolag",
  },
}));
vi.mock("@/contexts/CompanyContext", () => ({ useCompany: () => COMPANY }));
vi.mock("@/components/providers/FiscalScopeProvider", () => ({
  useFiscalScope: () => ({ periodId: state.periodId, ready: true }),
}));
vi.mock("@/components/settings/useSettings", () => ({
  useCompanySettings: () => ({ settings: { dimensions_enabled: false } }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useEmployees: () => ({ employees: state.employees }),
  useDimensions: () => ({ dimensions: [] }),
  useFiscalPeriods: () => ({
    periods: state.periodsLoading ? [] : [{ id: "p1" }],
    isLoading: state.periodsLoading,
  }),
}));
vi.mock("@/components/reports/DimensionFilter", () => ({
  DimensionFilter: ({
    onChange,
  }: {
    onChange: (next: { dimNo: string; code: string } | null) => void;
  }) => (
    <>
      <button
        type="button"
        onClick={() => onChange({ dimNo: "6", code: "P1" })}
      >
        filtrera
      </button>
      <button type="button" onClick={() => onChange(null)}>
        rensa
      </button>
    </>
  ),
}));
vi.mock("@/components/reports/FocusedReport", () => ({
  FocusedReport: (props: object) => (
    <div data-testid="focused">{JSON.stringify(props)}</div>
  ),
}));
vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: (props: AnchorHTMLAttributes<HTMLAnchorElement>) => <a {...props} />,
}));

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

function show(route: { options: { component?: unknown } }) {
  const Page = route.options.component as ComponentType;
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>
        <Page />
      </TooltipProvider>
    </IntlProvider>,
  );
}

const sent = () => apiFetch.mock.calls.map(([url]) => url as string);
const plain = (text: string | null) => (text ?? "").replace(/\s/g, " ");

// The build splits each route's component into a lazy chunk; load it so a page renders at once.
beforeAll(async () => {
  for (const route of [KpiRoute, ReportsRoute, SlugRoute, CashFlowRoute]) {
    await (
      route.options.component as { preload?: () => Promise<unknown> }
    ).preload?.();
  }
});
beforeEach(() => {
  vi.clearAllMocks();
  Object.assign(state, {
    periodId: "p1",
    periodsLoading: false,
    employees: [],
    slug: "resultatrapport",
  });
  window.localStorage.clear();
  vi.spyOn(SlugRoute, "useParams").mockImplementation(
    () => ({ slug: state.slug }) as never,
  );
});
afterEach(cleanup);

const KPI = {
  netResult: 4321,
  cashPosition: 98765,
  outstandingReceivables: 0,
  overdueReceivables: 0,
  vatLiability: 0,
  totalRevenue: 10000,
  totalExpenses: 5679,
  grossMargin: null,
  expenseRatio: null,
  avgPaymentDays: null,
  periodComplete: false,
  months: [{ label: "Jan", income: 10000, expenses: 5679, net: 4321 }],
  period: { start: "2026-01-01", end: "2026-12-31" },
  expenseComposition: { class4: 0, class5: 5679, class6: 0, class7: 0 },
  topExpenseAccounts: [
    { account_number: "5010", account_name: "Lokalhyra", total: 5679 },
  ],
  topSuppliers: [],
  topSuppliersUnconvertedFxCount: 0,
};
const STATUS = {
  unbooked_transactions: 3,
  bank: { feed_status: null, last_sync_at: null, stale: false },
};
const customize = () =>
  screen.getByRole("button", { name: sv.kpi.customize }) as HTMLButtonElement;

describe("/kpi", () => {
  beforeEach(() => {
    loadKPIPreferences.mockResolvedValue({
      ok: true,
      preferences: getDefaultPreferences(),
    });
    apiFetch.mockImplementation(async () =>
      json({ data: KPI, data_status: STATUS }),
    );
  });

  it("reads the scoped year's report and shows its figures with how current they are", async () => {
    show(KpiRoute);
    await screen.findByText(sv.kpi.def_cashPosition_label);
    expect(sent()).toEqual(["/reports/kpi?period_id=p1"]);
    expect(plain(document.body.textContent)).toContain("98 765");
    expect(document.body.textContent).toContain(sv.kpi.freshness_bank_none);
    expect(customize().disabled).toBe(false);
  });

  it("with the layout unread shows no panes and offers no save over it, until the retry reads it", async () => {
    loadKPIPreferences.mockResolvedValueOnce({ ok: false, reason: "timeout" });
    show(KpiRoute);
    await screen.findByText(sv.kpi.load_timeout);
    await screen.findByText(sv.kpi.costs_title);
    expect(customize().disabled).toBe(true);
    expect(screen.queryByText(sv.kpi.def_cashPosition_label)).toBeNull();
    fireEvent.click(screen.getByText(sv.kpi.load_retry));
    await screen.findByText(sv.kpi.def_cashPosition_label);
    expect(customize().disabled).toBe(false);
  });

  it("an expired session names itself instead of offering a retry", async () => {
    loadKPIPreferences.mockResolvedValueOnce({
      ok: false,
      reason: "server",
      status: 401,
      message: "Logga in igen.",
    });
    show(KpiRoute);
    await screen.findByText("Logga in igen.");
    expect(screen.queryByText(sv.kpi.load_retry)).toBeNull();
  });

  it("a refusal shows the server's sentence without a retry; a 500 offers one", async () => {
    apiFetch.mockResolvedValueOnce(
      json(
        {
          error: {
            code: "X",
            message: "Bolaget saknar räkenskapsår.",
            message_en: "No year.",
          },
        },
        404,
      ),
    );
    show(KpiRoute);
    await screen.findByText("Bolaget saknar räkenskapsår.");
    expect(screen.queryByRole("button", { name: /Försök igen/ })).toBeNull();
    cleanup();

    apiFetch.mockResolvedValueOnce(json({}, 500));
    show(KpiRoute);
    await screen.findByText(sv.kpi.fetch_failed);
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByText(sv.kpi.def_cashPosition_label);
  });

  it("a dimension filter narrows the request and hides the company-wide figures", async () => {
    show(KpiRoute);
    await screen.findByText(sv.kpi.def_cashPosition_label);
    fireEvent.click(screen.getByText("filtrera"));
    await waitFor(() =>
      expect(sent().at(-1)).toBe(
        "/reports/kpi?period_id=p1&dim_no=6&dim_code=P1",
      ),
    );
    await screen.findByText(sv.kpi.def_netResult_label);
    expect(screen.queryByText(sv.kpi.def_cashPosition_label)).toBeNull();
  });

  it("drops a superseded answer that lands after the newer one", async () => {
    show(KpiRoute);
    await screen.findByText(sv.kpi.def_cashPosition_label);
    let late: (res: Response) => void = () => {};
    apiFetch.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          late = resolve;
        }),
    );
    fireEvent.click(screen.getByText("filtrera"));
    fireEvent.click(screen.getByText("rensa"));
    await screen.findByText(sv.kpi.def_cashPosition_label);
    await act(async () =>
      late(json({ data: { ...KPI, cashPosition: 11111 }, data_status: null })),
    );
    expect(plain(document.body.textContent)).toContain("98 765");
    expect(plain(document.body.textContent)).not.toContain("11 111");
  });

  it("a refused save keeps the dialog and says why; a stored one closes it and re-reads the report", async () => {
    show(KpiRoute);
    await screen.findByText(sv.kpi.def_cashPosition_label);
    fireEvent.click(customize());
    const save = () => screen.getByRole("button", { name: sv.common.save });
    saveKPIPreferences.mockResolvedValueOnce({ ok: false, reason: "timeout" });
    fireEvent.click(save());
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: sv.kpi.save_failed_title,
          description: sv.kpi.save_timeout,
        }),
      ),
    );
    expect(screen.getByRole("dialog")).toBeTruthy();
    expect(sent()).toHaveLength(1);

    const stored = { ...getDefaultPreferences(), visibleKpis: ["netResult"] };
    saveKPIPreferences.mockResolvedValueOnce({ ok: true, preferences: stored });
    await waitFor(() =>
      expect((save() as HTMLButtonElement).disabled).toBe(false),
    );
    fireEvent.click(save());
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(sent()).toHaveLength(2);
    expect(saveKPIPreferences.mock.calls[1][0]).toMatchObject({
      preferences: getDefaultPreferences(),
      locale: "sv",
    });
    await screen.findByText(sv.kpi.def_netResult_label);
    expect(screen.queryByText(sv.kpi.def_cashPosition_label)).toBeNull();
  });

  it("without a fiscal year asks for nothing", async () => {
    state.periodId = null;
    show(KpiRoute);
    await waitFor(() => expect(loadKPIPreferences).toHaveBeenCalled());
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("the moms figure defaults to the declaration's 26xx accounts", () => {
    expect(
      KPI_DEFINITIONS.find((d) => d.id === "vatLiability")?.defaultAccounts,
    ).toEqual(
      "2610 2611 2612 2613 2614 2615 2616 2620 2621 2622 2623 2624 2625 2626 2630 2631 2632 2633 2634 2635 2636 2640 2641 2642 2645 2646 2647 2649".split(
        " ",
      ),
    );
  });
});

describe("/reports", () => {
  const open = (label: string) => fireEvent.click(screen.getByText(label));

  it("opens a report on its slug and remembers when", async () => {
    show(ReportsRoute);
    open(sv.reports.name_resultatrapport);
    expect(router.push).toHaveBeenCalledWith("/reports/resultatrapport");
    await screen.findByText(sv.reports.opened_today);
    const stored = JSON.parse(
      window.localStorage.getItem("Accounted:report-recents:c1") ?? "[]",
    );
    expect(stored.map((r: { s: string }) => r.s)).toEqual(["resultatrapport"]);
  });

  it("sends a report with a page of its own there, the årsredovisning with the year", () => {
    show(ReportsRoute);
    open(sv.reports.name_kassaflodesanalys);
    expect(router.push).toHaveBeenLastCalledWith("/reports/kassaflodesanalys");
    open(sv.reports.name_arsredovisning);
    expect(router.push).toHaveBeenLastCalledWith(
      "/bookkeeping/year-end/arsredovisning?period=p1",
    );
    expect(screen.queryByText(sv.reports.opened_today)).toBeNull();
  });

  it("lists the payroll reports only for a company with employees", () => {
    show(ReportsRoute);
    expect(screen.queryByText(sv.reports.name_semesterskuld)).toBeNull();
    cleanup();
    state.employees = [{ id: "e1" }];
    show(ReportsRoute);
    expect(screen.getByText(sv.reports.name_semesterskuld)).toBeTruthy();
  });

  it("search narrows the table and says when nothing matches", () => {
    show(ReportsRoute);
    const field = screen.getByLabelText(sv.reports.search_placeholder);
    fireEvent.change(field, { target: { value: "kassaflöde" } });
    expect(screen.getByText(sv.reports.name_kassaflodesanalys)).toBeTruthy();
    expect(screen.queryByText(sv.reports.name_resultatrapport)).toBeNull();
    fireEvent.change(field, { target: { value: "xyzzy" } });
    expect(document.body.textContent).toContain("xyzzy");
    expect(screen.queryByRole("table")).toBeNull();
  });
});

describe("/reports/$slug", () => {
  const redirectOf = (slug: string, searchStr = ""): unknown => {
    const beforeLoad = SlugRoute.options.beforeLoad as (opts: object) => void;
    try {
      beforeLoad({ params: { slug }, location: { searchStr } });
    } catch (thrown) {
      return (thrown as { options: { href: string } }).options.href;
    }
    return null;
  };

  it("redirects a report with a page of its own and keeps the autorun link", () => {
    expect(redirectOf("kassaflodesanalys", "?autorun=1")).toBe(
      "/reports/kassaflodesanalys",
    );
    expect(redirectOf("bank-reconciliation")).toBe("/reconciliation");
    expect(redirectOf("bank-reconciliation", "?autorun=1")).toBe(
      "/reconciliation?autorun=1",
    );
    expect(redirectOf("bank-reconciliation", "?autorun=2")).toBe(
      "/reconciliation",
    );
    expect(redirectOf("resultatrapport")).toBeNull();
    expect(redirectOf("finns-inte")).toBeNull();
  });

  const props = () =>
    JSON.parse(screen.getByTestId("focused").textContent ?? "{}");

  it("mounts the report once the company's years are read", () => {
    state.periodsLoading = true;
    show(SlugRoute);
    expect(screen.queryByTestId("focused")).toBeNull();
    cleanup();
    state.periodsLoading = false;
    show(SlugRoute);
    expect(props()).toEqual({
      slug: "resultatrapport",
      initialPeriods: [{ id: "p1" }],
      initialCompanyId: "c1",
    });
  });

  it("a report without a fiscal year waits for none", () => {
    state.slug = "vat-declaration";
    state.periodsLoading = true;
    show(SlugRoute);
    expect(props().initialPeriods).toEqual([]);
  });

  it("an unknown slug is not found", () => {
    state.slug = "finns-inte";
    vi.spyOn(console, "error").mockImplementation(() => {});
    let thrown: unknown;
    try {
      show(SlugRoute);
    } catch (error) {
      thrown = error;
    }
    expect(thrown).toMatchObject({ isNotFound: true });
  });
});

describe("/reports/kassaflodesanalys", () => {
  const amounts = (values: Record<string, number>) =>
    Object.fromEntries(
      KASSAFLODESANALYS_LAYOUT.map((row) => [row.key, values[row.key] ?? 0]),
    );
  const year = (
    start: string,
    end: string,
    values: Record<string, number>,
    more: object = {},
  ) =>
    ({
      period_start: start,
      period_end: end,
      amounts: amounts(values),
      likvida_medel: {
        ub: {
          kassamedel: 0,
          bank: 700,
          kortfristiga_placeringar: 0,
          koncernkonto: 0,
        },
      },
      unclassified_accounts: [],
      reconciliation: {
        delta_actual: 700,
        delta_calculated: 700,
        mismatch_amount: 0,
        is_reconciled: true,
      },
      ...more,
    }) as unknown as KassaflodesanalysYear;
  const report = (current: object, previous: object | null = null) =>
    json({
      data: {
        period_start: "2026-01-01",
        period_end: "2026-12-31",
        statement: { current, previous },
      },
    });
  const lines = sv.reports.cash_flow_lines;
  const download = () =>
    screen.getByRole("button", {
      name: sv.reports.download_pdf,
    }) as HTMLButtonElement;

  it("shows the statement's lines beside last year's, a zero line only where the layout keeps it", async () => {
    apiFetch.mockResolvedValue(
      report(
        year("2026-01-01", "2026-12-31", { rorelseresultat: 1234 }),
        year("2024-07-01", "2025-12-31", { erhallen_ranta: 55 }),
      ),
    );
    show(CashFlowRoute);
    await screen.findByText(lines.rorelseresultat);
    expect(sent()).toEqual(["/reports/kassaflodesanalys?period_id=p1"]);
    expect(screen.getAllByText("2026").length).toBe(4);
    expect(screen.getAllByText("2024/25").length).toBe(4);
    expect(plain(document.body.textContent)).toContain("1 234");
    // Only last year has it.
    expect(screen.getByText(lines.erhallen_ranta)).toBeTruthy();
    // Always shown, and never shown at zero.
    expect(screen.getByText(lines.betald_inkomstskatt)).toBeTruthy();
    expect(screen.queryByText(lines.nyemission)).toBeNull();
    expect(screen.getByText(sv.reports.cash_flow_liquid_bank)).toBeTruthy();
    expect(screen.queryByText(sv.reports.cash_flow_liquid_cash)).toBeNull();
    expect(screen.getByText(sv.reports.cash_flow_reconciled)).toBeTruthy();
  });

  it("names both years' accounts outside the ranges and the difference that remains", async () => {
    apiFetch.mockResolvedValue(
      report(
        year(
          "2026-01-01",
          "2026-12-31",
          { ovriga_poster: 9 },
          {
            unclassified_accounts: ["0999"],
            reconciliation: {
              delta_actual: 700,
              delta_calculated: 658,
              mismatch_amount: 42,
              is_reconciled: false,
            },
          },
        ),
        year(
          "2025-01-01",
          "2025-12-31",
          {},
          { unclassified_accounts: ["0998", "0999"] },
        ),
      ),
    );
    show(CashFlowRoute);
    await screen.findByText(sv.reports.cash_flow_not_reconciled);
    expect(document.body.textContent).toContain("0999, 0998");
    expect(screen.getByText(sv.reports.cash_flow_mismatch)).toBeTruthy();
  });

  it("a failed read says why and reads again", async () => {
    apiFetch.mockResolvedValueOnce(
      json(
        {
          error: {
            code: "X",
            message: "Räkenskapsåret hittades inte.",
            message_en: "No.",
          },
        },
        404,
      ),
    );
    show(CashFlowRoute);
    await screen.findByText("Räkenskapsåret hittades inte.");
    expect(download().disabled).toBe(true);
    apiFetch.mockResolvedValueOnce(
      report(year("2026-01-01", "2026-12-31", {})),
    );
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByText(lines.rorelseresultat);
  });

  it("downloads the PDF from the API once per click, and a failure gets one toast", async () => {
    apiFetch.mockResolvedValue(report(year("2026-01-01", "2026-12-31", {})));
    show(CashFlowRoute);
    await screen.findByText(lines.rorelseresultat);
    downloadFile.mockResolvedValueOnce({ ok: true });
    fireEvent.click(download());
    fireEvent.click(download());
    await waitFor(() => expect(download().disabled).toBe(false));
    expect(downloadFile).toHaveBeenCalledTimes(1);
    expect(downloadFile.mock.calls[0][0]).toMatchObject({
      url: expect.stringMatching(
        /^https?:\/\/.*\/reports\/kassaflodesanalys\/pdf\?period_id=p1$/,
      ),
      filename: "kassaflodesanalys-2026-01-01.pdf",
      locale: "sv",
    });
    expect(toast).not.toHaveBeenCalled();

    downloadFile.mockResolvedValueOnce({ ok: false, reason: "timeout" });
    fireEvent.click(download());
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    expect(toast.mock.calls[0][0]).toMatchObject({
      title: sv.reports.pdf_download_failed_title,
      description: sv.reports.pdf_download_timeout,
    });
  });
});
