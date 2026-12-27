// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ComponentProps, ReactElement, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { VatDeclarationCheck } from "@/lib/reports/vat-declaration-checks";
import {
  type VatCheckReviewInputs,
  vatCheckFingerprint,
} from "@/lib/vat/check-reviews";
import type { VatFilingRecord } from "@/lib/vat/filing-record";
import sv from "@/messages/sv.json";
import ARLedgerView from "./lazy-views/ARLedgerView";
import BalanceSheetView from "./lazy-views/BalanceSheetView";
import { VatChecksCard } from "./VatChecksCard";
import { VatFilingStatusCard } from "./VatFilingStatusCard";

/**
 * reports.web.04 part 2 (Accounted tests only the reskontra row, reskontra-aging-cell.test.tsx): Kontroll av underlaget
 * with its Korrigera worklist, the filing line with its lock offer, balansräkningen and kundreskontran.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const state = vi.hoisted(() => ({
  canWrite: true,
  role: "owner",
  periods: [] as unknown[],
  reports: {} as Record<string, unknown>,
}));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => state }));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company: { id: "c1" }, role: state.role }),
}));
vi.mock("@/lib/reference-data/hooks", () => ({
  useFiscalPeriods: () => ({ periods: state.periods, isLoading: false }),
  useAccounts: () => ({ accounts: [] }),
}));
vi.mock("@/lib/hooks/use-report-data", () => ({
  useReportData: (url: string) => {
    const path = new URL(url, "http://x").pathname;
    const key = Object.keys(state.reports).find((k) => path.endsWith(k));
    return {
      data: null,
      loading: false,
      error: null,
      refetch: () => {},
      ...(key ? (state.reports[key] as object) : {}),
    };
  },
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

const wrap = (element: ReactElement, client = new QueryClient()) => (
  <QueryClientProvider client={client}>
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{element}</TooltipProvider>
    </IntlProvider>
  </QueryClientProvider>
);
const show = (element: ReactElement) => render(wrap(element));
const text = () => (document.body.textContent ?? "").replace(/\s/g, " ");
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });

type Answer = (init?: { body?: string }) => Response;
/** Answers by "METHOD path", the query left out. */
let answers: Record<string, Answer>;
const VAT = "/reports/vat-declaration";
const calls = (key: string) =>
  apiFetch.mock.calls.filter(
    ([url, init]) =>
      `${init?.method ?? "GET"} ${String(url).split("?")[0]}` === key,
  );
const bodies = (key: string) =>
  calls(key).map(([, init]) => JSON.parse(init.body as string));

beforeEach(() => {
  state.canWrite = true;
  state.role = "owner";
  state.periods = [];
  state.reports = {};
  answers = {};
  toast.mockReset();
  apiFetch.mockReset().mockImplementation(async (url: string, init) => {
    const key = `${init?.method ?? "GET"} ${url.split("?")[0]}`;
    if (!answers[key]) throw new Error(`unanswered ${key}`);
    return answers[key](init);
  });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const gap = (id: string, number: number, extra: object = {}) => ({
  entryId: id,
  voucherSeries: "A",
  voucherNumber: number,
  entryDate: "2026-05-04",
  description: `Inköp ${number}`,
  rcOutputAccount: "2614",
  rcOutputAmount: 250,
  expectedBasisAmount: 1000,
  missingBasisAmount: 1000,
  rate: 0.25,
  supplierDefault: null,
  ...extra,
});
const US = {
  supplierType: "non_eu_business",
  country: "US",
  source: "directory",
};
const MISSING: VatDeclarationCheck = {
  code: "RC_BASIS_MISSING",
  status: "WARNING",
  message: "Verifikationer saknar basbelopp.",
  detail: "Mer om regeln.",
};
type ChecksProps = ComponentProps<typeof VatChecksCard>;
const card = (props: Partial<ChecksProps> = {}) => (
  <VatChecksCard
    checks={[MISSING]}
    periodType="quarterly"
    year={2026}
    period={2}
    onCorrected={() => {}}
    {...props}
  />
);
const GAPS = `GET ${VAT}/rc-basis-gaps`;
const FIX = `POST ${VAT}/rc-basis-gaps/fix`;
const REVIEWS = `${VAT}/check-reviews`;
const gapsAre = (...gaps: object[]) => {
  answers[GAPS] = () => json({ data: { gaps } });
};
const pick = (name: string, option: string, index = 0) => {
  fireEvent.click(
    screen.getAllByRole("button", { name })[index] as HTMLElement,
  );
  fireEvent.click(screen.getByRole("option", { name: option }));
};

describe("VatChecksCard: the worklist", () => {
  it("asks for the period's gaps and says a clean period is clean", async () => {
    gapsAre();
    show(
      card({
        checks: [],
        periodType: "yearly",
        period: 1,
        fiscalPeriodId: "f",
      }),
    );
    await waitFor(() => expect(calls(GAPS)).toHaveLength(1));
    expect(apiFetch.mock.calls[0]?.[0]).toBe(
      `${VAT}/rc-basis-gaps?periodType=yearly&year=2026&period=1&fiscal_period_id=f`,
    );
    expect(text()).toContain("Inga fel hittades i underlaget för perioden.");
    expect(text()).not.toContain("Verifikationer som saknar basbelopp");
  });

  it("never reads a failed fetch as no gaps, and asks again", async () => {
    answers[GAPS] = () => json({ error: { code: "X" } }, 500);
    show(card());
    await screen.findByText("Kunde inte hämta verifikationslistan");
    gapsAre(gap("e1", 1));
    fireEvent.click(screen.getByRole("button", { name: "Försök igen" }));
    await screen.findByText("Inköp 1");
  });

  it("keeps broken verifikat on screen when the aggregate check is quiet", async () => {
    gapsAre(gap("e1", 1));
    show(card({ checks: [] }));
    await screen.findByText("Verifikationer som saknar basbelopp (1)");
  });

  it("asks for a supplier type before anything is posted, then corrects the verifikat's every momssats", async () => {
    gapsAre(
      gap("e1", 1),
      gap("e1", 1, { rcOutputAccount: "2624", supplierDefault: US }),
      gap("e2", 2),
    );
    answers[FIX] = () => json({ data: { correctedId: "new" } });
    const onCorrected = vi.fn();
    show(card({ onCorrected }));
    await screen.findByText("Verifikationer som saknar basbelopp (2)");
    fireEvent.click(
      screen.getAllByRole("button", { name: "Korrigera" })[0] as HTMLElement,
    );
    expect(calls(FIX)).toHaveLength(0);
    expect(screen.getAllByRole("alert")[0]?.textContent).toBe(
      "Välj leverantörstyp innan du korrigerar.",
    );

    // The row opened on its own pickers: the second pair on the page.
    screen.getByRole("button", { name: "Dölj detaljer för verifikation A1" });
    pick("Leverantörstyp", "EU-leverantör", 1);
    pick("Typ av inköp", "Vara", 1);
    expect(screen.queryAllByRole("alert")).toHaveLength(0);
    fireEvent.click(
      screen.getAllByRole("button", { name: "Korrigera" })[0] as HTMLElement,
    );
    await waitFor(() => expect(onCorrected).toHaveBeenCalledOnce());
    expect(bodies(FIX)).toEqual([
      {
        entryId: "e1",
        supplierType: "eu_business",
        supplyType: "goods",
        perOutputAccount: [
          {
            rcOutputAccount: "2614",
            supplierType: "eu_business",
            supplyType: "goods",
          },
          {
            rcOutputAccount: "2624",
            supplierType: "non_eu_business",
            supplyType: "service",
          },
        ],
      },
    ]);
    expect(toast.mock.calls[0]?.[0]).toMatchObject({
      title: "Verifikation A1 korrigerad",
      description: "Storno + ny verifikation skapad.",
    });
    expect(screen.queryByText("Inköp 1")).toBeNull();
    screen.getByText("Inköp 2");
  });

  it("keeps a refused verifikat with its reason, and reads the list again when nothing was missing", async () => {
    gapsAre(gap("e1", 1, { supplierDefault: US }));
    answers[FIX] = () =>
      json(
        { error: { code: "PERIOD_LOCKED", message: "Perioden är låst." } },
        409,
      );
    const onCorrected = vi.fn();
    show(card({ onCorrected }));
    fireEvent.click(await screen.findByRole("button", { name: "Korrigera" }));
    expect((await screen.findByRole("alert")).textContent).not.toBe("");
    expect(onCorrected).not.toHaveBeenCalled();

    answers[FIX] = () =>
      json({ error: { code: "VAT_RC_BASIS_NOTHING_MISSING" } }, 409);
    fireEvent.click(screen.getByRole("button", { name: "Korrigera" }));
    await waitFor(() => expect(calls(GAPS)).toHaveLength(2));
    expect(onCorrected).toHaveBeenCalledOnce();
    expect(toast.mock.calls[0]?.[0].title).toBe("A1");
  });

  it("corrects all with one korrigering per verifikat after a confirm that counts the choices", async () => {
    gapsAre(
      gap("e1", 1, { supplierDefault: US }),
      gap("e2", 2),
      gap("e2", 2, { rcOutputAccount: "2624" }),
      gap("e3", 3),
    );
    answers[FIX] = (init) =>
      JSON.parse(init?.body as string).entryId === "e3"
        ? json({ error: { code: "PERIOD_LOCKED" } }, 409)
        : json({ data: { correctedId: "new" } });
    const onCorrected = vi.fn();
    show(card({ onCorrected }));
    const all = await screen.findByRole("button", {
      name: "Korrigera alla (3)",
    });
    expect(text()).toContain("1 av 3 verifikationer har leverantörstypen");
    fireEvent.click(all);
    expect(toast.mock.calls[0]?.[0].title).toBe(
      "2 verifikationer saknar leverantörstyp. Välj typ på raden eller för övriga rader ovan.",
    );
    expect(screen.getAllByRole("alert")).toHaveLength(3);

    pick("Leverantörstyp", "Svensk omvänd skattskyldighet");
    expect(screen.queryAllByRole("alert")).toHaveLength(0);
    fireEvent.click(all);
    const dialog = await screen.findByRole("dialog");
    expect(dialog.textContent).toContain("Korrigera 3 verifikationer?");
    expect(dialog.textContent).toContain(
      "3 rader klassificeras som svensk omvänd skattskyldighet, tjänst. 1 rad har leverantörstypen förvald",
    );
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Korrigera alla" }),
    );
    await waitFor(() => expect(onCorrected).toHaveBeenCalledOnce());
    expect(bodies(FIX).map((b) => b.entryId)).toEqual(["e1", "e2", "e3"]);
    expect(toast.mock.calls.at(-1)?.[0]).toEqual({
      title: "2 av 3 verifikationer korrigerade",
      description: "1 kunde inte korrigeras och ligger kvar i listan.",
    });
    screen.getByText("Inköp 3");
    expect(screen.queryByText("Inköp 2")).toBeNull();
  });

  it("coerces goods to a service when the toolbar moves outside the EU", async () => {
    gapsAre(gap("e1", 1));
    show(card());
    await screen.findByText("Inköp 1");
    pick("Leverantörstyp", "EU-leverantör");
    pick("Typ av inköp", "Vara");
    pick("Leverantörstyp", "Utanför EU");
    expect(
      screen.getAllByRole("button", { name: "Typ av inköp" })[0]?.textContent,
    ).toBe("Tjänst");
    fireEvent.click(
      screen.getAllByRole("button", { name: "Typ av inköp" })[0] as HTMLElement,
    );
    expect(screen.queryByRole("option", { name: "Vara" })).toBeNull();
    answers[FIX] = () => json({ data: {} });
    fireEvent.click(screen.getByRole("button", { name: "Korrigera" }));
    await waitFor(() => expect(calls(FIX)).toHaveLength(1));
    expect(bodies(FIX)[0]).toMatchObject({
      supplierType: "non_eu_business",
      supplyType: "service",
    });
  });

  it("folds by verifikat, not by row", async () => {
    gapsAre(
      ...[1, 2, 3, 4, 5, 6].flatMap((n) => [
        gap(`e${n}`, n),
        gap(`e${n}`, n, { rcOutputAccount: "2624" }),
      ]),
    );
    show(card());
    expect(await screen.findAllByText("Inköp 5")).toHaveLength(2);
    expect(screen.queryByText("Inköp 6")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Visa alla 6 verifikationer" }),
    );
    expect(screen.getAllByText("Inköp 6")).toHaveLength(2);
    screen.getByRole("button", { name: "Visa färre" });
  });

  it("offers no Korrigera when the basis is booked in another verifikat, and none to a reader", async () => {
    gapsAre(gap("e1", 1));
    const view = show(card({ rcBasisAdvisory: true }));
    await screen.findByText("Verifikationer utan eget basbelopp (1)");
    expect(screen.queryByRole("button", { name: /^Korrigera/ })).toBeNull();
    view.unmount();

    state.canWrite = false;
    show(card());
    const fix = await screen.findByRole<HTMLButtonElement>("button", {
      name: "Korrigera",
    });
    expect(fix.disabled).toBe(true);
    screen.getByText("Kräver skrivbehörighet.");
  });
});

describe("VatChecksCard: reviewed warnings", () => {
  const inputs = {
    declaration: { rutor: { ruta05: 1000 } },
    gaps: [],
  } as unknown as VatCheckReviewInputs;
  const warning: VatDeclarationCheck = {
    code: "REVENUE_ACCOUNT_WITHOUT_RUTA",
    status: "WARNING",
    message: "Ett intäktskonto saknar ruta.",
  };
  beforeEach(() => gapsAre());

  it("marks a warning with its note and the fingerprint on screen", async () => {
    answers[`POST ${REVIEWS}`] = () => json({ data: {} });
    const onReviewsChanged = vi.fn();
    show(card({ checks: [warning], reviewInputs: inputs, onReviewsChanged }));
    fireEvent.click(
      screen.getByRole("button", { name: "Markera som granskad" }),
    );
    fireEvent.change(screen.getByLabelText("Notering (valfritt)"), {
      target: { value: " Stämmer " },
    });
    fireEvent.click(screen.getByRole("button", { name: "Spara granskning" }));
    await waitFor(() => expect(onReviewsChanged).toHaveBeenCalledOnce());
    expect(bodies(`POST ${REVIEWS}`)).toEqual([
      {
        period_type: "quarterly",
        year: 2026,
        period: 2,
        check_code: "REVENUE_ACCOUNT_WITHOUT_RUTA",
        note: "Stämmer",
        expected_fingerprint: vatCheckFingerprint(warning, inputs),
      },
    ]);
  });

  it("offers no review of an error, nor before the scan has answered", () => {
    const view = show(
      card({
        checks: [{ ...warning, status: "ERROR" }],
        reviewInputs: inputs,
      }),
    );
    expect(
      screen.queryByRole("button", { name: "Markera som granskad" }),
    ).toBeNull();
    view.unmount();
    show(card({ checks: [warning], reviewInputs: null }));
    expect(
      screen.queryByRole("button", { name: "Markera som granskad" }),
    ).toBeNull();
  });

  it("shows who reviewed it and when, and undoes it", async () => {
    answers[`DELETE ${REVIEWS}`] = () => json({ data: { withdrawn: true } });
    const onReviewsChanged = vi.fn();
    show(
      card({
        checks: [
          {
            ...warning,
            review: {
              reviewed_at: "2026-07-01T10:00:00Z",
              reviewed_by: "u1",
              reviewed_by_label: "Anna",
              note: "Koll",
              source: "agent",
            },
          },
        ],
        reviewInputs: inputs,
        onReviewsChanged,
      }),
    );
    expect(text()).toContain(
      "Granskad 2026-07-01 av Anna (förslag från agent, godkänt): Koll",
    );
    expect(text()).toContain("Inga fel i underlaget.");
    fireEvent.click(screen.getByRole("button", { name: "Ångra" }));
    await waitFor(() => expect(onReviewsChanged).toHaveBeenCalledOnce());
    expect(calls(`DELETE ${REVIEWS}`)[0]?.[0]).toBe(
      `${REVIEWS}?period_type=quarterly&year=2026&period=2&check_code=REVENUE_ACCOUNT_WITHOUT_RUTA`,
    );
  });
});

describe("VatFilingStatusCard", () => {
  const record: VatFilingRecord = {
    deadline_id: "d",
    period_type: "quarterly",
    year: 2026,
    period: 3,
    tax_period: "2026-Q3",
    period_start: "2026-07-01",
    period_end: "2026-09-30",
    filed_on: "2026-11-10",
    source: "manual",
    reference: "KV-1",
  };
  const FILINGS = `${VAT}/filings`;
  type Props = ComponentProps<typeof VatFilingStatusCard>;
  const status = (props: Partial<Props> = {}) => (
    <VatFilingStatusCard
      periodType="quarterly"
      year={2026}
      period={3}
      fiscalYearEndMonth={12}
      periodLabel="Kvartal 3 2026"
      record={null}
      canWrite
      onChanged={() => {}}
      {...props}
    />
  );
  beforeEach(() => {
    vi.useFakeTimers({
      toFake: ["Date"],
      now: new Date("2026-11-12T09:00:00Z"),
    });
    answers["GET /settings"] = () =>
      json({ data: { bookkeeping_locked_through: null } });
  });

  it("is hidden while the period runs", () => {
    expect(show(status({ period: 4 })).container.textContent).toBe("");
    cleanup();
    // A räkenskapsår that ended in October, not one still running.
    show(status({ periodType: "yearly", period: 1, fiscalYearEndMonth: 10 }));
    screen.getByRole("button", { name: "Markera som inlämnad" });
  });

  it("records a filing dated after the period, never in the future", async () => {
    answers[`POST ${FILINGS}`] = () => json({ data: {} });
    const onChanged = vi.fn();
    show(status({ onChanged }));
    fireEvent.click(
      screen.getByRole("button", { name: "Markera som inlämnad" }),
    );
    const dialog = screen.getByRole("dialog");
    const typed =
      within(dialog).getByLabelText<HTMLInputElement>("Inlämningsdatum");
    const date = dialog.querySelector('input[type="date"]') as HTMLInputElement;
    expect([date.min, date.max, typed.value]).toEqual([
      "2026-10-01",
      "2026-11-12",
      "2026-11-12",
    ]);
    fireEvent.change(within(dialog).getByLabelText(/Skatteverkets referens/), {
      target: { value: " KV-9 " },
    });
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Markera som inlämnad" }),
    );
    await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
    expect(bodies(`POST ${FILINGS}`)).toEqual([
      {
        period_type: "quarterly",
        year: 2026,
        period: 3,
        filed_on: "2026-11-12",
        reference: "KV-9",
      },
    ]);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps the dialog open with the refusal", async () => {
    answers[`POST ${FILINGS}`] = () =>
      json({ error: { code: "NOT_A_CODE" } }, 500);
    show(status());
    fireEvent.click(
      screen.getByRole("button", { name: "Markera som inlämnad" }),
    );
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Markera som inlämnad",
      }),
    );
    await waitFor(() =>
      expect(
        screen.getByRole("dialog").querySelector(".text-destructive")
          ?.textContent,
      ).toBeTruthy(),
    );
  });

  it("undoes a filing marked by hand, and only that", async () => {
    answers[`DELETE ${FILINGS}`] = () => json({ data: {} });
    const onChanged = vi.fn();
    const view = show(status({ record, onChanged }));
    expect(text()).toContain(
      "Inlämnad 2026-11-10 · markerad för hand · referens KV-1",
    );
    fireEvent.click(screen.getByRole("button", { name: "Ångra markeringen" }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
    expect(calls(`DELETE ${FILINGS}`)[0]?.[0]).toBe(
      `${FILINGS}?period_type=quarterly&year=2026&period=3`,
    );
    view.unmount();
    show(status({ record: { ...record, source: "skatteverket" } }));
    expect(text()).toContain("bekräftad av Skatteverket");
    expect(
      screen.queryByRole("button", { name: "Ångra markeringen" }),
    ).toBeNull();
  });

  describe("the lock offer", () => {
    const OFFER = "Lås bokföringen t.o.m. 2026-09-30";

    it("locks the books through the period's last day", async () => {
      state.periods = [
        {
          id: "fy",
          period_start: "2025-01-01",
          period_end: "2025-12-31",
          is_closed: false,
        },
      ];
      answers["PUT /settings"] = () => json({ data: {} });
      show(status({ record }));
      fireEvent.click(await screen.findByRole("button", { name: OFFER }));
      const dialog = screen.getByRole("dialog");
      expect(dialog.textContent).toContain(
        "Räkenskapsåret som slutar 2025-12-31 är inte stängt",
      );
      fireEvent.click(
        within(dialog).getByRole("button", { name: "Lås bokföringen" }),
      );
      await waitFor(() =>
        expect(text()).toContain("bokföringen är låst t.o.m. 2026-09-30"),
      );
      expect(bodies("PUT /settings")).toEqual([
        { bookkeeping_locked_through: "2026-09-30" },
      ]);
      expect(screen.queryByRole("dialog")).toBeNull();
    });

    it("never moves back a lock date set since the page loaded", async () => {
      show(status({ record }));
      fireEvent.click(await screen.findByRole("button", { name: OFFER }));
      answers["GET /settings"] = () =>
        json({ data: { bookkeeping_locked_through: "2026-10-31" } });
      fireEvent.click(screen.getByRole("button", { name: "Lås bokföringen" }));
      await waitFor(() =>
        expect(text()).toContain("bokföringen är låst t.o.m. 2026-10-31"),
      );
      expect(calls("PUT /settings")).toHaveLength(0);
    });

    it("keeps the refusal in the dialog, gone the next time it opens", async () => {
      answers["PUT /settings"] = () =>
        json({ error: { code: "NOT_A_CODE" } }, 500);
      show(status({ record }));
      fireEvent.click(await screen.findByRole("button", { name: OFFER }));
      fireEvent.click(screen.getByRole("button", { name: "Lås bokföringen" }));
      await waitFor(() =>
        expect(text()).not.toContain("kan sedan inte skapas eller ändras"),
      );
      fireEvent.click(screen.getByRole("button", { name: "Avbryt" }));
      fireEvent.click(await screen.findByRole("button", { name: OFFER }));
      expect(text()).toContain("kan sedan inte skapas eller ändras");
    });

    it("is made only to an owner or admin", () => {
      const client = new QueryClient();
      client.setQueryData(["company_settings", "c1"], {
        bookkeeping_locked_through: null,
      });
      state.role = "member";
      const view = render(wrap(status({ record }), client));
      expect(screen.queryByRole("button", { name: OFFER })).toBeNull();
      state.role = "admin";
      view.rerender(wrap(status({ record }), client));
      screen.getByRole("button", { name: OFFER });
    });
  });
});

describe("BalanceSheetView", () => {
  const drilldown = {
    href: (account: string) => `/reports/huvudbok?account=${account}`,
    navigate: vi.fn(),
  };
  const report = {
    asset_sections: [
      {
        title: "Kassa och bank",
        rows: [
          { account_number: "1930", account_name: "Bank", amount: 700 },
          { account_number: "1910", account_name: "Kassa", amount: 300 },
        ],
        subtotal: 1000,
      },
      {
        title: "Fordringar",
        rows: [{ account_number: "1510", account_name: "Kund", amount: 50 }],
        subtotal: 50,
      },
    ],
    total_assets: 1050,
    equity_liability_sections: [],
    total_equity_liabilities: 1050,
  };
  const view = () => (
    <BalanceSheetView
      periodId="p"
      dateRange={{ fromDate: "2026-01-01", toDate: "2026-06-30" }}
      drilldown={drilldown}
    />
  );

  it("totals the sections, links each account and exports the shown window", () => {
    state.reports["/reports/balance-sheet"] = { data: report };
    show(view());
    expect(text()).toContain("Summa tillgångar1 050,00 kr");
    // One Summa row: the one-account group gets none.
    expect(screen.getAllByText("Summa")).toHaveLength(1);
    expect(text()).toContain("Inga poster.");
    expect(text()).toContain("Balanserar");
    expect(
      screen.getByRole("link", { name: "Bank" }).getAttribute("href"),
    ).toBe("/reports/huvudbok?account=1930");
    fireEvent.click(screen.getByText("700,00"));
    expect(drilldown.navigate).toHaveBeenCalledWith(
      "/reports/huvudbok?account=1930",
    );
    expect(
      screen.getByRole("link", { name: "pdf" }).getAttribute("href"),
    ).toMatch(
      /\/reports\/balance-sheet\/pdf\?period_id=p&from_date=2026-01-01&to_date=2026-06-30$/,
    );
  });

  it("names the difference and its diagnosis when the sheet does not balance", () => {
    state.reports["/reports/balance-sheet"] = {
      data: {
        ...report,
        total_equity_liabilities: 1000,
        imbalance_diagnosis: { message: "Ingående balans saknas." },
      },
    };
    show(view());
    expect(text()).toContain("Balanserar ej: differens 50,00 kr");
    screen.getByText("Ingående balans saknas.");
  });

  it("says an empty period and a failed load apart", () => {
    const first = show(view());
    screen.getByText("Ingen data för perioden");
    first.unmount();
    state.reports["/reports/balance-sheet"] = { error: "Trasigt" };
    show(view());
    screen.getByText("Trasigt");
    screen.getByRole("button", { name: "Försök igen" });
  });
});

describe("ARLedgerView", () => {
  const invoice = (id: string, extra: object = {}) => ({
    invoice_id: id,
    invoice_number: `F-${id}`,
    invoice_date: "2026-05-01",
    due_date: "2026-05-31",
    total: 1250,
    paid_amount: 250,
    outstanding: 1000,
    outstanding_sek: 1000,
    days_overdue: 12,
    currency: "SEK",
    ...extra,
  });
  const data = {
    ledger: {
      entries: [
        {
          customer_id: "k1",
          customer_name: "Kund AB",
          invoices: [
            invoice("1"),
            invoice("2", {
              invoice_number: "",
              paid_amount: 0,
              days_overdue: 0,
            }),
          ],
          current: 1000,
          days_1_30: 1000,
          days_31_60: 0,
          days_61_90: 0,
          days_90_plus: 0,
          total_outstanding: 2000,
        },
      ],
      total_outstanding: 2000,
      total_current: 1000,
      total_overdue: 1000,
      unpaid_count: 2,
      unconverted_fx_count: 1,
      register_coverage: {
        covers_from: "2026-01-01",
        has_pre_register_invoices: true,
      },
    },
    reconciliation: {
      ar_ledger_total: 2000,
      as_of_date: "2026-06-30",
      account_1510_balance: 2500,
      difference: -500,
      is_reconciled: false,
      unconverted_fx_count: 1,
      pre_register_ar_in_period: true,
    },
  };

  it("opens a customer on its invoices, each linked to its verifikat or itself", () => {
    state.reports["/reports/ar-ledger"] = { data };
    state.reports["/reports/ar-ledger/customer/k1/invoices"] = {
      data: {
        lines: [
          {
            invoice_id: "1",
            journal_entry_id: "je1",
            voucher_series: "B",
            voucher_number: 7,
          },
        ],
      },
    };
    show(<ARLedgerView periodId="p" />);
    expect(screen.queryByText("F-1")).toBeNull();
    fireEvent.click(screen.getByText("Kund AB"));
    expect(screen.getByRole("link", { name: "F-1" }).getAttribute("href")).toBe(
      "/bookkeeping/je1",
    );
    screen.getByText("B7");
    expect(
      screen.getByRole("link", { name: "(utkast)" }).getAttribute("href"),
    ).toBe("/invoices/2");
    expect(text()).toContain("12 dagar förfallen");
    expect(text()).toContain("Ej förfallen");
    expect(text()).toContain("Betalt: 250,00 SEK");
    fireEvent.click(screen.getByText("Kund AB"));
    expect(screen.queryByText("F-1")).toBeNull();
  });

  it("explains a difference only by what the period holds", () => {
    state.reports["/reports/ar-ledger"] = { data };
    const first = show(<ARLedgerView periodId="p" />);
    expect(text()).toContain("Kundfordringar (1510 + 1513) saldo");
    screen.getByText("Ej avstämd - kontrollera bokföring");
    expect(text()).toContain("innan du letar felbokning");
    first.unmount();
    state.reports["/reports/ar-ledger"] = {
      data: {
        ...data,
        reconciliation: {
          ...data.reconciliation,
          pre_register_ar_in_period: false,
        },
      },
    };
    show(<ARLedgerView periodId="p" />);
    expect(text()).not.toContain("innan du letar felbokning");
  });

  it("exports the date in the field", () => {
    state.reports["/reports/ar-ledger"] = { data };
    show(<ARLedgerView periodId="p" />);
    fireEvent.change(screen.getByLabelText("Per datum"), {
      target: { value: "2026-03-31" },
    });
    expect(
      screen.getByRole("link", { name: "xlsx" }).getAttribute("href"),
    ).toMatch(/\/reports\/ar-ledger\/xlsx\?as_of_date=2026-03-31$/);
  });
});
