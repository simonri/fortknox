// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/tooltip-provider";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import type { ReactElement, ReactNode } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { VAT_RUTA_LABELS, type VatDeclarationRutor } from "@/types";
import VatDeclarationView from "./lazy-views/VatDeclarationView";

/**
 * reports.web.04 part 5 (Accounted tests this view only through the source pins of dialog-escape.test.ts and
 * settings-save-doors.test.ts): the momsdeklaration's page, its period, its four steps and the momsverifikat.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
const download = vi.hoisted(() => vi.fn());
vi.mock("@/lib/hooks/use-export-download", () => ({
  useExportDownload: () => ({ pending: false, download }),
}));
const state = vi.hoisted(() => ({
  canWrite: true,
  periods: [] as unknown[],
  settings: null as Record<string, unknown> | null,
  settingsFailed: false,
  refetchSettings: vi.fn(),
  form: null as Record<string, any> | null,
  panel: null as Record<string, any> | null,
}));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => state }));
vi.mock("@/lib/reference-data/hooks", () => ({
  useFiscalPeriods: () => ({ periods: state.periods, isLoading: false }),
}));
vi.mock("@/components/settings/useSettings", () => ({
  useCompanySettings: () => ({
    settings: state.settings,
    isLoading: false,
    loadFailed: state.settingsFailed,
    refetch: state.refetchSettings,
  }),
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ href, children }: { href: string; children: ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));
vi.mock("@tanstack/react-router", async (original) => ({
  ...(await original<typeof import("@tanstack/react-router")>()),
  Link: ({ to, children }: { to: string; children: ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));
vi.mock("@/components/bookkeeping/JournalEntryForm", () => ({
  default: (props: Record<string, unknown>) => {
    state.form = props;
    return <div>verifikatformulär</div>;
  },
}));
vi.mock("@/components/reports/SkatteverketPanel", () => ({
  SKATTEVERKET_DIRECT_FILING: false,
  SkatteverketPanel: (props: Record<string, ReactNode>) => {
    state.panel = props;
    return (
      <div>
        {props.actions}
        {props.help}
      </div>
    );
  },
}));
vi.mock("@/components/payments/PayDeclarationViaBankButton", () => ({
  PayDeclarationViaBankButton: ({
    source,
    prompt,
  }: {
    source: object;
    prompt: string;
  }) => (
    <div data-testid="pay" data-source={JSON.stringify(source)}>
      {prompt}
    </div>
  ),
}));
vi.mock("@/components/common/FyPicker", () => ({
  FyPicker: ({
    value,
    onChange,
  }: {
    value: string | null;
    onChange: (id: string, period: unknown) => void;
  }) => (
    <button
      type="button"
      onClick={() => onChange("fy25", state.periods[0])}
    >{`Räkenskapsår: ${value}`}</button>
  ),
}));

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const text = () => (document.body.textContent ?? "").replace(/\s/g, " ");
const show = (element: ReactElement = <VatDeclarationView />) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>{element}</TooltipProvider>
    </IntlProvider>,
  );

type Answer = (query: URLSearchParams) => Response;
/** Answers by "METHOD path", the query left out. */
let answers: Record<string, Answer>;
const VAT = "/reports/vat-declaration";
const calls = (key: string) =>
  apiFetch.mock.calls.filter(
    ([url, init]) =>
      `${init?.method ?? "GET"} ${String(url).split("?")[0]}` === key,
  );
const lastQuery = (key: string) =>
  Object.fromEntries(
    new URLSearchParams(String(calls(key).at(-1)?.[0]).split("?")[1]),
  );
const step = (name: RegExp) => screen.findByRole("tab", { name });
const go = async (name: RegExp) => fireEvent.click(await step(name));

const rutor = (over: Partial<VatDeclarationRutor> = {}) => ({
  ...(Object.fromEntries(
    Object.keys(VAT_RUTA_LABELS).map((key) => [key, 0]),
  ) as unknown as VatDeclarationRutor),
  ...over,
});
/** 100 000,40 kr of sales at 25 %, 5 000,75 kr of input VAT: 20 000,15 kr to pay, 20 000 kr as filed. */
const SALES = {
  ruta05: 100003.6,
  ruta10: 25000.9,
  ruta48: 5000.75,
  ruta49: 20000.15,
};
const declaration = (over: Partial<VatDeclarationRutor> = SALES) => ({
  period: {
    type: "quarterly",
    year: 2026,
    period: 2,
    start: "2026-04-01",
    end: "2026-06-30",
  },
  rutor: rutor(over),
  invoiceCount: 3,
  transactionCount: 7,
  breakdown: {
    invoices: { base25: 100003.6, base12: 0, base6: 0 },
    transactions: { ruta48: 0 },
    receipts: { ruta48: 0 },
  },
});
const proposal = (over: object = {}) => ({
  period: {
    type: "quarterly",
    year: 2026,
    period: 2,
    start: "2026-04-01",
    end: "2026-06-30",
  },
  period_label: "Kvartal 2 2026",
  entry_date: "2026-06-30",
  entry_date_reason: null,
  description: "Momsredovisning Kvartal 2 2026",
  lines: [
    { account_number: "2611", debit_amount: 25000.9, credit_amount: 0 },
    { account_number: "2641", debit_amount: 0, credit_amount: 5000.75 },
    { account_number: "2650", debit_amount: 0, credit_amount: 20000 },
    { account_number: "3740", debit_amount: 0, credit_amount: 0.15 },
  ],
  filed_net: 20000,
  rounding_amount: 0.15,
  is_empty: false,
  partly_settled: false,
  existing_entries: [],
  ...over,
});
const booked = (over: object = {}) => ({
  id: "je4",
  status: "posted",
  entry_date: "2026-06-30",
  source_type: "vat_settlement",
  voucher_series: "A",
  voucher_number: 4,
  ...over,
});
const filing = (over: object = {}) => ({
  deadline_id: "d1",
  period_type: "quarterly",
  year: 2026,
  period: 2,
  tax_period: "2026-Q2",
  period_start: "2026-04-01",
  period_end: "2026-06-30",
  filed_on: "2026-08-10",
  source: "manual",
  reference: null,
  changed_after_filing: null,
  ...over,
});

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-08-15T10:00:00Z"));
  state.canWrite = true;
  state.periods = [];
  state.settings = {
    company_id: "c1",
    entity_type: "aktiebolag",
    fiscal_year_start_month: 1,
    vat_registered: true,
    vat_number: "SE556012579001",
    moms_period: "quarterly",
  };
  state.settingsFailed = false;
  state.refetchSettings.mockReset();
  state.form = null;
  state.panel = null;
  toast.mockReset();
  download.mockReset();
  answers = {
    [`GET ${VAT}`]: () => json({ data: declaration() }),
    [`GET ${VAT}/filings`]: () => json({ data: [] }),
    [`GET ${VAT}/rc-basis-gaps`]: () => json({ data: { gaps: [] } }),
    [`GET ${VAT}/check-reviews`]: () => json({ data: [] }),
    [`GET ${VAT}/not-momsredovisning`]: () => json({ data: [] }),
    [`GET ${VAT}/settlement-proposal`]: () => json({ data: proposal() }),
  };
  apiFetch.mockReset().mockImplementation(async (url: string, init) => {
    const [path, query] = url.split("?");
    const key = `${init?.method ?? "GET"} ${path}`;
    if (!answers[key]) throw new Error(`unanswered ${key}`);
    return answers[key](new URLSearchParams(query));
  });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("the period", () => {
  it("opens on the most recently ended one, and past the filed ones", async () => {
    show();
    await step(/Granska/);
    expect(lastQuery(`GET ${VAT}`)).toEqual({
      periodType: "quarterly",
      year: "2026",
      period: "2",
    });
    cleanup();
    answers[`GET ${VAT}/filings`] = () => json({ data: [filing()] });
    show();
    await screen.findByRole("button", { name: "Redovisningsperiod" });
    await waitFor(() =>
      expect(lastQuery(`GET ${VAT}`)).toMatchObject({ period: "3" }),
    );
  });

  it("asks a yearly filer's declaration for the räkenskapsår, and for the one picked", async () => {
    state.settings = { ...state.settings, moms_period: "yearly" };
    state.periods = [
      {
        id: "fy25",
        name: "2024/2025",
        period_start: "2024-05-01",
        period_end: "2025-04-30",
      },
      // Omläggning: a second year ends in 2025, so the year alone does not name the picked one.
      {
        id: "fy25b",
        name: "2025",
        period_start: "2025-05-01",
        period_end: "2025-12-31",
      },
      {
        id: "fy26",
        name: "2026",
        period_start: "2026-01-01",
        period_end: "2026-06-30",
      },
    ];
    show();
    await step(/Granska/);
    expect(lastQuery(`GET ${VAT}`)).toEqual({
      periodType: "yearly",
      year: "2026",
      period: "1",
      fiscal_period_id: "fy26",
    });
    expect(lastQuery(`GET ${VAT}/settlement-proposal`)).toMatchObject({
      fiscal_period_id: "fy26",
    });
    await go(/Lämna in/);
    expect(state.panel?.fiscalYearEnd).toEqual({ year: 2026, month: 6 });
    fireEvent.click(screen.getByRole("button", { name: "Räkenskapsår: fy26" }));
    await waitFor(() =>
      expect(lastQuery(`GET ${VAT}`)).toMatchObject({
        year: "2025",
        fiscal_period_id: "fy25",
      }),
    );
  });

  it("names a filed period whose books moved, and opens it", async () => {
    answers[`GET ${VAT}/filings`] = () =>
      json({
        data: [
          filing({
            period: 1,
            filed_on: "2026-05-10",
            changed_after_filing: {
              changed_after: "2026-05-10T22:00:00Z",
              rutor_change: { ruta49: 500 },
              verifikat: ["A60", "A61", "A62", "A63"].map((voucher) => ({
                voucher,
              })),
            },
          }),
        ],
      });
    show();
    const open = await screen.findByRole("button", {
      name: sv.reports.vat_filed_changed_open,
    });
    expect(text()).toContain("Kvartal 1 2026");
    expect(text()).toContain("A60, A61, A62");
    expect(text()).not.toContain("A63");
    expect(text()).toContain("+500");
    fireEvent.click(open);
    await waitFor(() =>
      expect(lastQuery(`GET ${VAT}`)).toMatchObject({ period: "1" }),
    );
  });
});

describe("what stands in the way of a declaration", () => {
  it("says so for a company without settings, not registered, or without a VAT number", async () => {
    const titles: [Record<string, unknown> | null, string][] = [
      [null, "Skatteinställningar saknas"],
      [
        { company_id: "c1", vat_registered: false },
        "Företaget är inte momsregistrerat",
      ],
      [
        { company_id: "c1", vat_registered: true, moms_period: null },
        "Redovisningsperiod för moms saknas",
      ],
    ];
    for (const [settings, title] of titles) {
      state.settings = settings;
      show();
      await screen.findByText(title);
      cleanup();
    }
    expect(calls(`GET ${VAT}`)).toHaveLength(0);
  });

  it("offers a failed settings read again instead of calling it a missing row", async () => {
    state.settings = null;
    state.settingsFailed = true;
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Försök igen" }));
    expect(state.refetchSettings).toHaveBeenCalledOnce();
    expect(text()).not.toContain("Skatteinställningar saknas");
  });

  it("collects a missing redovisningsperiod in place, through the settings route", async () => {
    state.settings = { ...state.settings, moms_period: null };
    let refuse = true;
    answers["PUT /settings"] = () =>
      refuse
        ? json(
            { error: { code: "X", message: "Perioden går inte att ändra." } },
            400,
          )
        : json({ data: {} });
    show();
    const monthly = await screen.findByRole("button", { name: "Varje månad" });
    fireEvent.click(monthly);
    await screen.findByText("Perioden går inte att ändra.");
    expect(state.refetchSettings).not.toHaveBeenCalled();
    refuse = false;
    state.refetchSettings.mockImplementation(async () => {
      state.settings = { ...state.settings, moms_period: "monthly" };
    });
    fireEvent.click(monthly);
    await waitFor(() =>
      expect(lastQuery(`GET ${VAT}`)).toEqual({
        periodType: "monthly",
        year: "2026",
        period: "6",
      }),
    );
    expect(JSON.parse(calls("PUT /settings")[1][1].body)).toEqual({
      moms_period: "monthly",
    });
  });

  it("shows why the declaration did not load, and asks again", async () => {
    answers[`GET ${VAT}`] = () =>
      json({ error: { code: "X", message: "Perioden är för lång." } }, 400);
    show();
    await screen.findByText("Perioden är för lång.");
    answers[`GET ${VAT}`] = () => json({ data: declaration() });
    fireEvent.click(screen.getByRole("button", { name: "Försök igen" }));
    await step(/Granska/);
  });
});

describe("Kontrollera and Granska", () => {
  it("opens on Granska with ruta 49 as filed, and what it is in ören", async () => {
    show();
    expect((await step(/Granska/)).getAttribute("aria-selected")).toBe("true");
    expect((await step(/Granska/)).textContent?.replace(/\s/g, " ")).toContain(
      "20 000,00 kr att betala",
    );
    const body = text();
    expect(body).toContain("Moms att betala20 000,00 kr");
    expect(body).toContain("Exakt i ören: 20 000,15 kr.");
    expect(body).toContain("05Momspliktig försäljning100 003,60 kr");
    // Rows with nothing in them, and their sections, are left out.
    expect(body).not.toContain("Utgående moms 12%");
    expect(body).not.toContain("Moms vid import");
    expect(body).not.toContain("Omvänd skattskyldighet (inköp)");
  });

  it("shows a box that only holds a negative base", async () => {
    answers[`GET ${VAT}`] = () =>
      json({ data: declaration({ ...SALES, ruta35: -1200 }) });
    show();
    await screen.findByText("Försäljning undantagen från moms");
    expect(text()).toMatch(
      /35Varuförsäljning till annat EU-land[-−]1 200,00 kr/,
    );
  });

  it("opens a period without VAT on Kontrollera", async () => {
    answers[`GET ${VAT}`] = () => json({ data: declaration({}) });
    show();
    await waitFor(async () =>
      expect((await step(/Kontrollera/)).getAttribute("aria-selected")).toBe(
        "true",
      ),
    );
  });

  it("holds the filing on verifikat without basbelopp, though the totals agree", async () => {
    answers[`GET ${VAT}`] = () =>
      json({
        data: declaration({
          ...SALES,
          ruta21: 400000,
          ruta30: 100000,
          ruta48: 105000.75,
          ruta49: 20000.15,
        }),
      });
    answers[`GET ${VAT}/rc-basis-gaps`] = () =>
      json({
        data: {
          gaps: [
            {
              entryId: "g1",
              voucherSeries: "A",
              voucherNumber: 9,
              entryDate: "2026-05-04",
              description: "Inköp",
              outputAccount: "2614",
              vatAmount: 250,
              expectedBasis: 1000,
              actualBasis: 0,
              missingBasis: 1000,
              rate: 0.25,
            },
          ],
        },
      });
    show();
    expect((await step(/Kontrollera/)).textContent).toContain("1 fel");
    expect((await step(/Kontrollera/)).getAttribute("aria-selected")).toBe(
      "true",
    );
    await go(/Lämna in/);
    expect(state.panel?.localBlocked).toBe(true);
    await go(/Bokför/);
    await screen.findByText(/Det finns fel under steg 1/);
  });

  it("does not call the underlag faultless when the scan failed, and does not block", async () => {
    answers[`GET ${VAT}/rc-basis-gaps`] = () => json({ error: "x" }, 500);
    show();
    expect((await step(/Kontrollera/)).textContent).toContain("1 varning");
    await go(/Lämna in/);
    expect(state.panel?.localBlocked).toBe(false);
  });

  it("unfolds a ruta on its verifikat for the period", async () => {
    answers[`GET ${VAT}/ruta/10/sources`] = () =>
      json({ error: { code: "X", message: "Rutan gick inte att läsa." } }, 500);
    show();
    const row = (await screen.findByText("Utgående moms 25%")).closest("tr");
    fireEvent.click(within(row as HTMLElement).getByRole("button"));
    await screen.findByText("Rutan gick inte att läsa.");
    expect(lastQuery(`GET ${VAT}/ruta/10/sources`)).toEqual({
      periodType: "quarterly",
      year: "2026",
      period: "2",
    });
  });
});

describe("Bokför", () => {
  it("opens the momsverifikat filled from the proposal, for the period it settles", async () => {
    show();
    await go(/Bokför/);
    fireEvent.click(
      await screen.findByRole("button", { name: "Skapa verifikat" }),
    );
    await screen.findByText("verifikatformulär");
    expect(state.form).toMatchObject({
      sourceType: "vat_settlement",
      initialDate: "2026-06-30",
      initialDescription: "Momsredovisning Kvartal 2 2026",
      extraBody: {
        vat_settlement_period: {
          period_type: "quarterly",
          year: 2026,
          period: 2,
        },
      },
    });
    expect(
      state.form?.initialLines.map((line: Record<string, string>) => [
        line.account_number,
        line.debit_amount,
        line.credit_amount,
      ]),
    ).toEqual([
      ["2611", "25000.90", ""],
      ["2641", "", "5000.75"],
      ["2650", "", "20000.00"],
      ["3740", "", "0.15"],
    ]);
    const asked = calls(`GET ${VAT}/settlement-proposal`).length;
    state.form?.onCreated();
    await waitFor(() =>
      expect(calls(`GET ${VAT}/settlement-proposal`)).toHaveLength(asked + 1),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("does not book a period twice, nor for a viewer", async () => {
    answers[`GET ${VAT}/settlement-proposal`] = () =>
      json({ data: proposal({ existing_entries: [booked()] }) });
    show();
    expect((await step(/Bokför/)).textContent).toContain("bokförd A4");
    await go(/Bokför/);
    const create = () =>
      screen.findByRole<HTMLButtonElement>("button", {
        name: "Skapa verifikat",
      });
    expect((await create()).disabled).toBe(true);
    expect(screen.getByRole("link", { name: /^A4/ }).getAttribute("href")).toBe(
      "/bookkeeping/je4",
    );
    // The app's own momsredovisning is annulled, never marked.
    expect(text()).not.toContain("inte momsredovisning");
    cleanup();
    state.canWrite = false;
    answers[`GET ${VAT}/settlement-proposal`] = () =>
      json({ data: proposal() });
    show();
    await go(/Bokför/);
    expect((await create()).disabled).toBe(true);
    expect(text()).toContain("Du har läsbehörighet och kan inte bokföra.");
  });

  it("says what a posted momsredovisning left, and that step 3 is not done", async () => {
    answers[`GET ${VAT}/settlement-proposal`] = () =>
      json({
        data: proposal({
          partly_settled: true,
          existing_entries: [
            booked(),
            booked({ id: "je2", voucher_number: 2 }),
          ],
          lines: [
            { account_number: "2611", debit_amount: 100, credit_amount: 0 },
            { account_number: "2650", debit_amount: 0, credit_amount: 100 },
          ],
        }),
      });
    show();
    // The number, not the check mark of a finished step.
    expect((await step(/Bokför/)).textContent).toBe(
      "3Bokförmoms kvar att bokföra",
    );
    await go(/Bokför/);
    await screen.findByRole("link", { name: /^A2/ });
    const items = screen
      .getAllByRole("listitem")
      .map((li) => (li.textContent ?? "").replace(/\s/g, " "));
    expect(items).toHaveLength(2);
    expect(items[0]).toMatch(/2611.*100,00/);
    expect(items[1]).toMatch(/2650.*100,00/);
  });

  it("says why the verifikat is dated after the period, links a draft, and names an empty period", async () => {
    answers[`GET ${VAT}/settlement-proposal`] = () =>
      json({
        data: proposal({
          entry_date: "2026-07-01",
          entry_date_reason: "period_locked",
          existing_entries: [booked({ id: "d9", status: "draft" })],
        }),
      });
    show();
    expect((await step(/Bokför/)).textContent).toContain("utkast finns");
    await go(/Bokför/);
    await screen.findByText(
      /Perioden som periodens sista dag hör till är låst/,
    );
    expect(
      screen
        .getByRole("link", { name: "utkast för momsen i perioden" })
        .getAttribute("href"),
    ).toBe("/bookkeeping/d9");
    cleanup();
    answers[`GET ${VAT}/settlement-proposal`] = () =>
      json({ data: proposal({ is_empty: true, lines: [] }) });
    show();
    await go(/Bokför/);
    await screen.findByText("Ingen moms att bokföra för perioden.");
  });

  it("marks a verifikat as no momsredovisning, reads both figures again and can undo it", async () => {
    answers[`GET ${VAT}/settlement-proposal`] = () =>
      json({
        data: proposal({
          existing_entries: [booked({ source_type: "manual" })],
        }),
      });
    show();
    await go(/Bokför/);
    const t = sv.reports;
    const named = (message: string) => message.replace("{voucher}", "A4");
    const confirm = async () => {
      fireEvent.click(
        await screen.findByRole("button", {
          name: named(t.vat_not_settlement_action),
        }),
      );
      fireEvent.click(
        await screen.findByRole("button", {
          name: t.vat_not_settlement_confirm,
        }),
      );
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    };
    let refused = true;
    answers[`POST ${VAT}/not-momsredovisning`] = () =>
      refused
        ? json({ error: { code: "X", message: "Perioden är låst." } }, 409)
        : json({ data: {} });
    await confirm();
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: t.vat_not_settlement_failed,
          description: "Perioden är låst.",
        }),
      ),
    );
    refused = false;
    answers[`GET ${VAT}/not-momsredovisning`] = () =>
      json({
        data: [
          {
            journal_entry_id: "je4",
            voucher_series: "A",
            voucher_number: 4,
            entry_date: "2026-06-30",
          },
        ],
      });
    answers[`GET ${VAT}/settlement-proposal`] = () =>
      json({ data: proposal() });
    const reads = calls(`GET ${VAT}`).length;
    await confirm();
    await screen.findByText(named(t.vat_not_settlement_marked));
    expect(
      calls(`POST ${VAT}/not-momsredovisning`).map(([, init]) =>
        JSON.parse(init.body),
      ),
    ).toEqual([{ journal_entry_id: "je4" }, { journal_entry_id: "je4" }]);
    expect(calls(`GET ${VAT}`)).toHaveLength(reads + 1);
    expect(lastQuery(`GET ${VAT}/not-momsredovisning`)).toEqual({
      period_type: "quarterly",
      year: "2026",
      period: "2",
    });
    answers[`DELETE ${VAT}/not-momsredovisning`] = () => json({ data: {} });
    answers[`GET ${VAT}/not-momsredovisning`] = () => json({ data: [] });
    fireEvent.click(
      screen.getByRole("button", { name: t.vat_not_settlement_undo }),
    );
    await waitFor(() =>
      expect(screen.queryByText(named(t.vat_not_settlement_marked))).toBeNull(),
    );
    expect(lastQuery(`DELETE ${VAT}/not-momsredovisning`)).toEqual({
      journal_entry_id: "je4",
    });
  });
});

describe("Lämna in", () => {
  it("saves the file and the PDF for the period from the API", async () => {
    show();
    await go(/Lämna in/);
    for (const [item, path] of [
      ["Fil för uppladdning (XML)", "eskd"],
      ["Momsdeklaration (PDF)", "pdf"],
    ]) {
      fireEvent.keyDown(screen.getByRole("button", { name: "Ladda ner" }), {
        key: "Enter",
      });
      fireEvent.click(await screen.findByRole("menuitem", { name: item }));
      expect(String(download.mock.lastCall?.[0])).toMatch(
        new RegExp(
          `/reports/vat-declaration/${path}\\?periodType=quarterly&year=2026&period=2$`,
        ),
      );
    }
    expect(screen.queryByTestId("pay")).toBeNull();
  });

  it("offers to pay a filed declaration, and reads the filings again after a kvittens", async () => {
    // Everything through the running quarter is filed: the page stays on it.
    answers[`GET ${VAT}/filings`] = () =>
      json({ data: [filing(), filing({ period: 3 })] });
    show();
    expect((await step(/Lämna in/)).textContent).toContain("inlämnad");
    await go(/Lämna in/);
    const pay = await screen.findByTestId("pay");
    expect(JSON.parse(pay.dataset.source ?? "")).toEqual({
      source: "vat_declaration",
      period_type: "quarterly",
      year: 2026,
      period: 3,
    });
    expect((pay.textContent ?? "").replace(/\s/g, " ")).toContain("20 000,00");
    state.panel?.onFilingConfirmed();
    await waitFor(() => expect(calls(`GET ${VAT}/filings`)).toHaveLength(2));
  });

  it("walks the steps from the bar at the bottom", async () => {
    show();
    fireEvent.click(
      await screen.findByRole("button", { name: "Nästa: Bokför momsen" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Nästa: Lämna in" }));
    expect((await step(/Lämna in/)).getAttribute("aria-selected")).toBe("true");
    expect(screen.queryByRole("button", { name: /^Nästa/ })).toBeNull();
  });
});
