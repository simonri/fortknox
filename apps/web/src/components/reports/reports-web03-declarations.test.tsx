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
import type { AnchorHTMLAttributes, ReactElement } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { NEDeclaration } from "@/lib/reports/ne-bilaga/types";
import type { PeriodiskSammanstallningReport } from "@/lib/reports/periodisk-sammanstallning";
import type { ReportSourceFetcher } from "@/lib/reports/source-lines";
import sv from "@/messages/sv.json";
import { NEDeclarationView } from "./NEDeclarationView";
import { PeriodiskSammanstallningView } from "./PeriodiskSammanstallningView";
import { REPORT_TOOLBAR_SLOT_ID, ReportExportMenu } from "./ReportExportMenu";
import {
  ReportRowExpansion,
  useReportRowExpansion,
} from "./ReportRowExpansion";
import { type SemesterskuldData, SemesterskuldView } from "./SemesterskuldView";

/**
 * reports.web.03 part 2 (no Accounted test renders these components): the export menu, the row expansion, the
 * NE-bilaga, the periodisk sammanställning and the semesterskuld.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
const downloadFile = vi.hoisted(() => vi.fn());
vi.mock("@/lib/browser/download-file", () => ({
  downloadFile,
  RENDERED_DOWNLOAD_TIMEOUT_MS: 60_000,
}));
const toast = vi.hoisted(() => vi.fn());
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast }),
}));
vi.mock("@/lib/api-base-url", () => ({
  apiUrl: (path: string) => `api:${path}`,
}));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: (props: AnchorHTMLAttributes<HTMLAnchorElement>) => <a {...props} />,
}));
const state = vi.hoisted(() => ({ canWrite: true }));
vi.mock("@/lib/hooks/use-can-write", () => ({ useCanWrite: () => state }));
vi.mock("@/components/ui/account-number", () => ({
  AccountNumber: ({ number }: { number: string }) => <span>{number}</span>,
}));
vi.mock("@/components/salary/VacationLiabilityConfirmDialog", () => ({
  ReconcileVacationLiabilityDialog: ({
    open,
    asOf,
    onDone,
  }: {
    open: boolean;
    asOf: string;
    onDone: () => void;
  }) =>
    open ? (
      <button type="button" onClick={onDone}>
        avstämning {asOf}
      </button>
    ) : null,
}));

const wrap = (element: ReactElement) => (
  <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
    <TooltipProvider>{element}</TooltipProvider>
  </IntlProvider>
);
const show = (element: ReactElement) => render(wrap(element));
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const plain = (text: string | null | undefined) =>
  (text ?? "").replace(/\s/g, " ").replace(/\u2212/g, "-");
const row = (text: string) =>
  screen
    .getAllByRole("row")
    .map((r) => plain(r.textContent))
    .find((r) => r.includes(text));
const page = () => plain(document.body.textContent);
const sent = () => apiFetch.mock.calls.map(([url]) => url as string);

beforeEach(() => {
  state.canWrite = true;
  downloadFile.mockResolvedValue({ ok: true });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
  apiFetch.mockReset();
});

describe("ReportExportMenu", () => {
  const open = () =>
    fireEvent.keyDown(screen.getByRole("button", { name: "Exportera" }), {
      key: "Enter",
    });

  it("names each format, saves the one chosen and says why nothing was saved", async () => {
    downloadFile.mockResolvedValueOnce({
      ok: false,
      reason: "server",
      message: "Servern säger nej",
    });
    show(
      <ReportExportMenu
        items={[
          { format: "pdf", href: "api:/r?format=pdf" },
          { format: "xlsx", href: "api:/r?format=xlsx" },
          { format: "csv", href: "api:/r?format=csv" },
          { format: "xml", href: "api:/r?format=xml" },
        ]}
      />,
    );
    open();
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual([
      "Ladda ner PDF",
      "Ladda ner Excel",
      "Ladda ner CSV",
      "Ladda ner XML-fil",
    ]);
    await act(async () => fireEvent.click(screen.getByText("Ladda ner Excel")));
    expect(downloadFile).toHaveBeenCalledTimes(1);
    expect(downloadFile.mock.calls[0][0]).toMatchObject({
      url: "api:/r?format=xlsx",
      filename: "export.xlsx",
      preferServerFilename: true,
    });
    expect(toast).toHaveBeenCalledWith(
      expect.objectContaining({ description: "Servern säger nej" }),
    );
  });

  it("moves into the report page's top bar, and stays in place without one", () => {
    const { container } = show(
      <div>
        <div id={REPORT_TOOLBAR_SLOT_ID} />
        <main>
          <ReportExportMenu items={[{ format: "pdf", href: "x" }]}>
            <span>syskon</span>
          </ReportExportMenu>
        </main>
      </div>,
    );
    const slot = document.getElementById(REPORT_TOOLBAR_SLOT_ID);
    expect(slot?.textContent).toBe("Exporterasyskon");
    expect(container.querySelector("main")?.textContent).toBe("");
    cleanup();
    const alone = show(
      <ReportExportMenu>
        <span>syskon</span>
      </ReportExportMenu>,
    );
    expect(alone.container.textContent).toBe("syskon");
    cleanup();
    expect(show(<ReportExportMenu items={[]} />).container.innerHTML).toBe("");
  });
});

describe("ReportRowExpansion", () => {
  const line = {
    journal_entry_id: "je1",
    voucher_series: "A",
    voucher_number: 12,
    date: "2025-03-01",
    description: "Hyra mars",
    debit: 1234.5,
    credit: 0,
  };
  function Row({ fetcher }: { fetcher: ReportSourceFetcher }) {
    const expansion = useReportRowExpansion(fetcher, "5010");
    return (
      <table>
        <tbody>
          <tr>
            <td>{expansion.toggle}</td>
          </tr>
          {expansion.panel(6)}
        </tbody>
      </table>
    );
  }

  it("fetches the verifikat on the first opening only and keeps focus on the toggle", async () => {
    const fetcher = vi.fn(async () => ({
      lines: [line, { ...line, journal_entry_id: "", debit: 0, credit: 7 }],
    }));
    show(<Row fetcher={fetcher} />);
    expect(fetcher).not.toHaveBeenCalled();
    const button = screen.getByRole("button", { name: "Visa verifikat" });
    button.focus();
    fireEvent.click(button);
    const link = await screen.findByRole("link", { name: "A12" });
    expect(link.getAttribute("href")).toBe("/bookkeeping/je1");
    expect(screen.getByRole("button", { name: "Dölj verifikat" })).toBe(button);
    expect(document.activeElement).toBe(button);
    expect(button.getAttribute("aria-expanded")).toBe("true");
    const panel = document.getElementById(
      button.getAttribute("aria-controls") ?? "",
    );
    expect(panel?.getAttribute("colspan")).toBe("6");
    const voucherRows = [
      ...(panel?.querySelectorAll(":scope table tbody tr") ?? []),
    ];
    expect(voucherRows.map((r) => plain(r.textContent))).toEqual([
      "A122025-03-01Hyra mars1 234,50",
      "-2025-03-01Hyra mars7,00",
    ]);
    fireEvent.click(button);
    expect(screen.queryByText("Hyra mars")).toBeNull();
    fireEvent.click(button);
    expect(screen.getAllByText("Hyra mars")).toHaveLength(2);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("says when there are none, and what went wrong", async () => {
    const inline = (fetcher: ReportSourceFetcher) =>
      show(
        <table>
          <tbody>
            <tr>
              <ReportRowExpansion fetcher={fetcher} colSpan={3} rowId="r" />
            </tr>
          </tbody>
        </table>,
      );
    inline(async () => ({ lines: [] }));
    fireEvent.click(screen.getByRole("button", { name: "Visa verifikat" }));
    await screen.findByText("Inga underliggande verifikat.");
    cleanup();
    inline(async () => {
      throw new Error("Nätet är nere");
    });
    fireEvent.click(screen.getByRole("button", { name: "Visa verifikat" }));
    await screen.findByText("Nätet är nere");
  });
});

describe("NEDeclarationView", () => {
  const zeros = (prefix: string, count: number) =>
    Object.fromEntries(
      Array.from({ length: count }, (_, i) => [`${prefix}${i + 1}`, 0]),
    );
  const declaration = (overrides: object = {}) =>
    ({
      rutor: { ...zeros("R", 11), R1: 5000.9, R4: 100, R5: 2000, R6: -50 },
      breakdown: {
        R5: {
          accounts: [
            { accountNumber: "4010", accountName: "Inköp", amount: 2000 },
          ],
        },
      },
      balans: { ...zeros("B", 16), B9: 900, B10: 700, B16: 200 },
      balansBreakdown: {},
      sida2: { R12: 3151, R13: 80, R14: 0 },
      sida2Breakdown: {
        R13: {
          items: [
            {
              accountNumber: "6072",
              description: "Representation",
              amount: 60,
            },
            { accountNumber: null, description: "Sparad siffra", amount: 20 },
          ],
        },
        R14: { items: [] },
      },
      warnings: [],
      sruBlockers: [],
      ...overrides,
    }) as unknown as NEDeclaration;

  it("shows the rutor with costs negated, the balance sheet, sida 2 and R11", async () => {
    const data = declaration();
    data.rutor.R11 = -3151;
    apiFetch.mockResolvedValue(json({ data }));
    show(<NEDeclarationView periodId="p1" />);
    await screen.findByText("Summa intäkter");
    expect(sent()).toEqual(["/reports/ne-bilaga?period_id=p1"]);
    expect(row("R1Förs")).toContain("5 000 kr");
    expect(row("Momsfria")).toBeUndefined();
    expect(row("Summa intäkter")).toBe("Summa intäkter5 100 kr");
    expect(row("Varuinköp")).toContain("-2 000 kr");
    expect(row("Övriga kostnader")).toMatch(/kostnader50 kr$/);
    expect(row("Summa kostnader")).toBe("Summa kostnader-1 950 kr");
    fireEvent.click(screen.getByRole("button", { name: "Visa konton för R5" }));
    expect(row("Inköp")).toContain("-2 000 kr");
    expect(row("Kassa och bank")).toContain("900 kr");
    expect(row("Eget kapital")).toContain("700 kr");
    expect(row("Övriga skulder")).toContain("200 kr");
    expect(row("Bokfört resultat")).toContain("3 151 kr");
    expect(
      screen.queryByRole("button", { name: "Visa konton för R12" }),
    ).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Visa konton för R13" }),
    );
    expect(row("Representation")).toContain("60 kr");
    // A saved figure without an account has no row of its own.
    expect(screen.queryByText("Sparad siffra")).toBeNull();
    const foot = screen.getByText("Årets resultat").parentElement;
    expect(plain(foot?.textContent)).toBe("R11Årets resultat-3 151 kr");
    expect(foot?.lastElementChild?.className).toContain("text-destructive");
  });

  it("downloads the SRU file, and says why one was not made", async () => {
    apiFetch.mockResolvedValue(json({ data: declaration() }));
    downloadFile.mockResolvedValueOnce({
      ok: false,
      reason: "server",
      message: "Servern säger nej",
    });
    show(<NEDeclarationView periodId="p1" />);
    const button = await screen.findByRole("button", {
      name: /Ladda ner SRU-fil/,
    });
    await act(async () => fireEvent.click(button));
    expect(downloadFile).toHaveBeenCalledWith({
      url: "api:/reports/ne-bilaga?period_id=p1&format=sru",
      filename: "NE_SRU.zip",
      preferServerFilename: true,
      timeoutMs: 60_000,
    });
    expect(screen.getByRole("alert").textContent).toBe("Servern säger nej");
    downloadFile.mockRejectedValueOnce(new Error("x"));
    await act(async () => fireEvent.click(button));
    expect(screen.getByRole("alert").textContent).toBe(
      "Kunde inte ladda ner SRU-filer",
    );
  });

  it("makes no file of a blocked declaration", async () => {
    apiFetch.mockResolvedValue(
      json({
        data: declaration({
          warnings: ["R11 skiljer", "Två"],
          sruBlockers: ["x"],
        }),
      }),
    );
    show(<NEDeclarationView periodId="p1" />);
    const button = await screen.findByRole("button", {
      name: /Ladda ner SRU-fil/,
    });
    expect(button.hasAttribute("disabled")).toBe(true);
    expect(screen.getByText("2 varningar")).toBeTruthy();
    expect(screen.getByText("R11 skiljer")).toBeTruthy();
  });

  it("shows the year asked for last, and asks again after a failure", async () => {
    let first: (r: Response) => void = () => {};
    apiFetch.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        first = resolve;
      }),
    );
    apiFetch.mockRejectedValueOnce(new Error("nät"));
    apiFetch.mockResolvedValueOnce(json({ data: declaration() }));
    const { rerender } = show(<NEDeclarationView periodId="p1" />);
    rerender(wrap(<NEDeclarationView periodId="p2" />));
    await screen.findByText("Kunde inte hämta NE-bilaga");
    await act(async () => first(json({ data: declaration() })));
    expect(screen.queryByText("Summa intäkter")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByText("Summa intäkter");
    expect(sent().at(-1)).toBe("/reports/ne-bilaga?period_id=p2");
  });
});

describe("PeriodiskSammanstallningView", () => {
  const PATH = "/reports/periodisk-sammanstallning";
  const report = (
    overrides: Partial<PeriodiskSammanstallningReport> = {},
  ): PeriodiskSammanstallningReport => ({
    period: {
      type: "quarterly",
      year: 2025,
      period: 4,
      start: "2025-10-01",
      end: "2025-12-31",
      label: "Kvartal 4 2025",
    },
    rows: [
      {
        country: "DE",
        vatNumber: "123456789",
        services: 1200,
        goods: 0,
        triangulation: 300,
        customerId: "k1",
        customerName: "Kunde GmbH",
        hasBlockingIssue: false,
      },
      {
        country: "FI",
        vatNumber: "12345678",
        services: 0,
        goods: 5000,
        triangulation: 0,
        customerId: null,
        customerName: null,
        hasBlockingIssue: false,
      },
    ],
    warnings: [],
    totals: {
      services: 1200,
      goods: 5000,
      triangulation: 300,
      grand: 6500,
      rowCount: 2,
    },
    reconciliation: {
      ruta39: 1200,
      ruta35: 5000,
      ruta38: 300,
      matches: true,
      tolerance: 1,
    },
    ...overrides,
  });
  const empty = {
    rows: [],
    totals: {
      services: 0,
      goods: 0,
      triangulation: 0,
      grand: 0,
      rowCount: 0,
    },
  };
  const choose = (trigger: string, option: string) => {
    fireEvent.keyDown(screen.getByLabelText(trigger), { key: "Enter" });
    fireEvent.keyDown(screen.getByRole("option", { name: option }), {
      key: "Enter",
    });
  };

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-02-10T12:00:00Z"));
    Element.prototype.scrollIntoView = vi.fn();
  });

  it("opens on the period that ended last and lists its buyers with the file for it", async () => {
    apiFetch.mockImplementation(async () => json({ data: report() }));
    show(<PeriodiskSammanstallningView />);
    await screen.findByText("Periodisk sammanställning: Kvartal 4 2025");
    expect(sent()).toEqual([`${PATH}?periodType=quarterly&year=2025&period=4`]);
    expect(screen.getByText("2 rader")).toBeTruthy();
    expect(row("123456789")).toBe(
      "DE1234567891 200-300Tjänster + TrepartKunde GmbH",
    );
    expect(
      screen.getByRole("link", { name: "Kunde GmbH" }).getAttribute("href"),
    ).toBe("/customers/k1");
    expect(row("12345678-")).toBe("FI12345678-5 000-Varor-");
    expect(row("Totalt")).toBe("Totalt1 2005 000300");
    expect(page()).toContain(
      "Stämmer mot momsdeklarationen (Ruta 39: 1 200 kr, Ruta 35: 5 000 kr, Ruta 38: 300 kr)",
    );
    expect(page()).toContain(
      "Inlämnas digitalt senast den 25 januari 2026 via e-tjänsten",
    );
    await act(async () =>
      fireEvent.click(screen.getByRole("button", { name: /Ladda ner CSV/ })),
    );
    expect(downloadFile.mock.calls[0][0]).toMatchObject({
      url: `api:${PATH}/csv?periodType=quarterly&year=2025&period=4`,
      filename: "periodisk-sammanstallning.csv",
    });
  });

  it("follows the picker: monthly starts at the last ended month, and Uppdatera asks again", async () => {
    apiFetch.mockImplementation(async () => json({ data: report() }));
    show(<PeriodiskSammanstallningView />);
    await screen.findByText("2 rader");
    choose("Periodicitet", "Månadsvis");
    await waitFor(() =>
      expect(sent().at(-1)).toBe(
        `${PATH}?periodType=monthly&year=2026&period=1`,
      ),
    );
    choose("Period", "Mars");
    choose("År", "2024");
    const last = `${PATH}?periodType=monthly&year=2024&period=3`;
    await waitFor(() => expect(sent().at(-1)).toBe(last));
    const refresh = screen.getByRole("button", { name: "Uppdatera rapporten" });
    await waitFor(() => expect(refresh.hasAttribute("disabled")).toBe(false));
    const before = sent().length;
    fireEvent.click(refresh);
    await waitFor(() => expect(sent()).toHaveLength(before + 1));
    expect(sent().at(-1)).toBe(last);
    // Never the new periodicity with the old one's period.
    expect(sent()).not.toContain(
      `${PATH}?periodType=monthly&year=2025&period=4`,
    );
    await waitFor(() => expect(refresh.hasAttribute("disabled")).toBe(false));
  });

  it("blocks the file on errors and links each warning to what it is about", async () => {
    apiFetch.mockResolvedValue(
      json({
        data: report({
          warnings: [
            {
              level: "error",
              code: "MISSING_VAT_NUMBER",
              message: "VAT-nummer saknas",
              customerId: "k1",
              invoiceId: "f1",
            },
            {
              level: "warning",
              code: "MIXED_CUSTOMER_SETTLEMENT",
              message: "Flera kunder",
              journalEntryId: "je1",
              voucher: "A66",
              amount: 250,
            },
          ],
          reconciliation: {
            ruta39: 1000,
            ruta35: null,
            ruta38: 300,
            matches: false,
            tolerance: 1,
          },
        }),
      }),
    );
    show(<PeriodiskSammanstallningView />);
    await screen.findByText("1 fel måste åtgärdas");
    expect(screen.getByText("Varningar (1)")).toBeTruthy();
    expect(
      screen
        .getByRole("button", { name: /Ladda ner CSV/ })
        .hasAttribute("disabled"),
    ).toBe(true);
    for (const [name, href] of [
      ["Öppna kund", "/customers/k1"],
      ["Öppna faktura", "/invoices/f1"],
      ["Öppna verifikat A66", "/bookkeeping/je1"],
    ])
      expect(screen.getByRole("link", { name }).getAttribute("href")).toBe(
        href,
      );
    expect(page()).toContain("250 kr");
    expect(page()).toContain(
      "Avviker från momsdeklarationen: kontrollera bokföringen. Ruta 39: 1 000 kr, Ruta 35: 0 kr, Ruta 38: 300 kr.",
    );
  });

  it("has nothing to file only when no EU sale is left without a buyer", async () => {
    apiFetch.mockResolvedValueOnce(json({ data: report(empty) }));
    show(<PeriodiskSammanstallningView />);
    await screen.findByText("Inga EU-försäljningar i perioden");
    expect(page()).not.toContain("Inlämnas digitalt");
    expect(page()).not.toContain("Stämmer mot momsdeklarationen");
    cleanup();
    apiFetch.mockResolvedValueOnce(
      json({
        data: report({
          ...empty,
          warnings: [
            {
              level: "warning",
              code: "UNATTRIBUTED_EU_SALE",
              message: "Köpare saknas",
            },
          ],
        }),
      }),
    );
    show(<PeriodiskSammanstallningView />);
    await screen.findByText("Köpare saknas");
    expect(screen.queryByText("Inga EU-försäljningar i perioden")).toBeNull();
  });

  it("asks again after a failure", async () => {
    apiFetch.mockRejectedValueOnce(new Error("nät"));
    apiFetch.mockResolvedValueOnce(json({ data: report() }));
    show(<PeriodiskSammanstallningView />);
    await screen.findByText("Kunde inte hämta periodisk sammanställning.");
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    await screen.findByText("2 rader");
  });
});

describe("SemesterskuldView", () => {
  const employee = {
    employeeId: "e1",
    employeeName: "Anna",
    vacationDaysEntitled: 25,
    vacationDaysTaken: 7.5,
    vacationDaysRemaining: 17.5,
    vacationDaysOffRemaining: 14,
    vacationDaysSaved: 3,
    computedLiability: 10000.1,
    computedAvgifter: 3142.03,
    liabilityDays: 20.5,
    dayValue: 1500,
    variablePay: 0,
    earningPay: 400,
    dayValueEstimated: true,
  };
  const report = (
    difference: number | null,
    overrides: object = {},
  ): SemesterskuldData =>
    ({
      rows: [employee],
      totals: { computedTotal: 13142.13, advanceVacationDebt: 0 },
      asOfDate: "2025-12-31",
      vacationYearStart: "2025-04-01",
      check:
        difference === null
          ? null
          : {
              booked2920: 9000.1,
              booked2940: 2000.2,
              computedDifferenceTotal: difference,
            },
      ...overrides,
    }) as unknown as SemesterskuldData;
  const answer = (data: SemesterskuldData) =>
    apiFetch.mockImplementation(async () => json({ data }));

  it("sets the computed liability against the books and offers to book the difference", async () => {
    answer(
      report(2141.83, {
        totals: { computedTotal: 13142.13, advanceVacationDebt: 500 },
      }),
    );
    show(<SemesterskuldView periodId="p 1" />);
    await screen.findByText("Anna");
    const path = "/reports/vacation-liability?period_id=p%201";
    expect(sent()).toEqual([path]);
    expect(row("Anna")).toBe("Anna257,517,5313 142,13");
    expect(row("Summa")).toBe("Summa13 142,13");
    expect(page()).toContain(
      "Per 2025-12-31 · Dagar för semesteråret som börjar 2025-04-01",
    );
    expect(page()).toMatch(/Bokfört ligger 2 141,83 kr under/);
    expect(page()).toContain("Bokfört (2920/2940) 11 000,30 kr");
    expect(page()).not.toContain("samma som den beräknade");
    expect(page()).toMatch(/Förskottsskuld .*: 500,00/);
    fireEvent.keyDown(screen.getByRole("button", { name: "Exportera" }), {
      key: "Enter",
    });
    await act(async () => fireEvent.click(screen.getByText("Ladda ner PDF")));
    expect(downloadFile.mock.calls[0][0].url).toBe(`api:${path}&format=pdf`);
    fireEvent.click(screen.getByRole("button", { name: "Stäm av" }));
    fireEvent.click(screen.getByText("avstämning 2025-12-31"));
    await waitFor(() => expect(sent()).toEqual([path, path]));
  });

  it("opens the make-up of an amount", async () => {
    answer(report(null));
    show(<SemesterskuldView periodId="p1" />);
    await screen.findByText("Anna");
    const amount = screen
      .getAllByText((text) => plain(text) === "13 142,13")
      .find((node) => node.className.includes("cursor-help")) as HTMLElement;
    fireEvent.focus(amount.closest("button") ?? amount);
    const detail = plain((await screen.findByRole("tooltip")).textContent);
    expect(detail).toMatch(/20,5 dagar à 1 500 kr/);
    expect(detail).toMatch(/intjänad hittills i år 400 kr/);
    expect(detail).not.toContain("rörliga");
    expect(detail).toMatch(/Sociala avgifter 3 142,03 kr/);
    expect(detail).toContain("Dagvärdet är uppskattat");
    expect(detail).toContain("14 lediga dagar kvar");
  });

  it("takes a difference within a krona as none, and a viewer books nothing", async () => {
    answer(report(1));
    show(<SemesterskuldView periodId="p1" />);
    await screen.findByText(/samma som den beräknade skulden/);
    expect(page()).not.toContain("Bokfört ligger");
    cleanup();
    state.canWrite = false;
    answer(report(-1.01));
    show(<SemesterskuldView periodId="p1" />);
    await screen.findByText(/över den beräknade skulden/);
    expect(screen.queryByRole("button", { name: "Stäm av" })).toBeNull();
  });

  it("is empty without employees, liability or a booked rest", async () => {
    const none = {
      rows: [],
      totals: { computedTotal: 0, advanceVacationDebt: 0 },
    };
    answer(report(0, none));
    show(<SemesterskuldView periodId="p1" />);
    await screen.findByText("Ingen semesterskuld");
    cleanup();
    answer(report(-900, none));
    show(<SemesterskuldView periodId="p1" />);
    await screen.findByText(/över den beräknade skulden/);
  });

  it("keeps the report when a refresh fails, and asks again after a failure", async () => {
    apiFetch.mockRejectedValueOnce(new Error("nät"));
    show(<SemesterskuldView periodId="p1" />);
    await screen.findByText("Kunde inte hämta semesterskulden");
    apiFetch.mockResolvedValueOnce(json({ data: report(2141.83) }));
    fireEvent.click(screen.getByRole("button", { name: /Försök igen/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Stäm av" }));
    apiFetch.mockRejectedValueOnce(new Error("nät"));
    fireEvent.click(screen.getByText("avstämning 2025-12-31"));
    await waitFor(() =>
      expect(page()).toContain(plain(sv.common.refresh_failed)),
    );
    expect(screen.getByText("Anna")).toBeTruthy();
    expect(page()).not.toContain("Bokfört ligger");
  });
});
