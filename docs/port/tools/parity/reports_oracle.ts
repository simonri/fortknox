/**
 * Oracle for the report generators and their pure parts (record_reports_api01.py).
 *
 * companyReports(): {data, reports}. `data` is one company over two räkenskapsår as rows, which the Python test writes to
 * the database; `reports` what Accounted's generators answer on it, over lib/measures/__tests__/fake-ledger.ts.
 *
 * cashFlow(books): the kassaflödesanalys of one generated year, {report} or {refused}.
 *
 * The rest are the exported functions, bundled where one input serves several.
 */
import "./vitest_stand_in";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import {
  K2_BR_LAYOUT,
  k2BrSectionForAccount,
} from "@/lib/bokslut/ixbrl/k2-mapper";
import {
  createFakeLedger,
  type FakeEntry,
} from "@/lib/measures/__tests__/fake-ledger";
import { generateARLedger } from "@/lib/reports/ar-ledger";
import {
  ArchiveFolder,
  collectBytes,
  deflatedJsonArray,
} from "@/lib/reports/archive-folder";
import { generateBalansrapport } from "@/lib/reports/balansrapport";
import { class8GroupOf, splitClass8 } from "@/lib/reports/class-8-groups";
import { validateBalanceContinuity } from "@/lib/reports/continuity-check";
import { parseReportDateRange } from "@/lib/reports/date-range";
import { generateDimensionCross } from "@/lib/reports/dimension-cross";
import { generateDimensionPnl } from "@/lib/reports/dimension-pnl";
import {
  type DimensionPnlMeasure,
  dimensionPnlMeasure,
} from "@/lib/reports/dimension-pnl-measure";
import {
  type FullArchiveOptions,
  generateFullArchive,
} from "@/lib/reports/full-archive-export";
import {
  type GeneralLedgerCursor,
  generateGeneralLedger,
  generateGeneralLedgerAccountPage,
  generateGeneralLedgerArrangedPage,
  generateGeneralLedgerOverview,
} from "@/lib/reports/general-ledger";
import {
  arrangeLedgerRows,
  parseLedgerRowSort,
} from "@/lib/reports/general-ledger-rows";
import {
  buildIncomeStatementFromRows,
  generateIncomeStatement,
} from "@/lib/reports/income-statement";
import {
  generateJournalRegister,
  generateJournalRegisterPage,
  type JournalRegisterCursor,
} from "@/lib/reports/journal-register";
import { generateKassaflodesanalysWithStatement } from "@/lib/reports/kassaflodesanalys";
import {
  aggregateTopSuppliers,
  averagePaymentDays,
  calculateCashPosition,
  calculateExpenseRatio,
  calculateGrossMargin,
  calculateVatLiability,
} from "@/lib/reports/kpi";
import { parseLedgerAsOfDate } from "@/lib/reports/ledger-as-of";
import {
  generatePeriodiskSammanstallning,
  reconcilePsAgainstVatDeclaration,
} from "@/lib/reports/periodisk-sammanstallning";
import { buildPeriodiskSammanstallningCsv } from "@/lib/reports/periodisk-sammanstallning-csv";
import {
  paymentsAsOfFromFacts,
  resolveOutstandingAsOf,
} from "@/lib/reports/reskontra-payments";
import { generateResultatrapport } from "@/lib/reports/resultatrapport";
import {
  salaryJournalGroupTotals,
  salaryJournalTotals,
  toSalaryJournalRow,
} from "@/lib/reports/salary-journal";
import { encodeSIEToCP437, generateSIEExport } from "@/lib/reports/sie-export";
import { generateSupplierLedger } from "@/lib/reports/supplier-ledger";
import {
  calculateVatDeclaration,
  customerLossVatAdjustment,
  resolvePeriodDates,
  rutorFromTotals,
} from "@/lib/reports/vat-declaration";
import { fetchDynamicVatAccounts } from "@/lib/reports/vat-revenue-accounts";
import {
  exportFilename,
  reportToWorkbook,
  xlsxFilename,
} from "@/lib/reports/xlsx-export";
import { writeZip } from "@/lib/reports/zip-writer";

type Row = Record<string, any>;
type Line = [
  account: string,
  debit: number,
  credit: number,
  dimensions?: Record<string, string>,
  text?: string,
];
type Entry = Omit<FakeEntry, "lines"> & { lines: Row[] };

const id = (kind: string, n: number) =>
  `${kind}0000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const CO = id("c", 1);

/** The RPCs the fake ledger leaves out, over its own rows. */
function ledger(
  data: { fiscalPeriods: Row[]; chart: Row[]; entries: Entry[] },
  extraTables: Record<string, Row[]> = {},
) {
  let n = 0;
  const lineRows = data.entries.flatMap((entry) =>
    entry.lines.map((line) => ({
      id: `00000000-0000-4000-9000-${String(++n).padStart(12, "0")}`,
      journal_entry_id: entry.id,
      account_number: line.account_number,
      debit_amount: line.debit,
      credit_amount: line.credit,
      dimensions: line.dimensions ?? {},
      line_description: line.text ?? null,
    })),
  );
  const fakeOf = (entries: Entry[]) =>
    createFakeLedger({
      companyId: CO,
      fiscalPeriods: data.fiscalPeriods,
      chart: data.chart as never,
      entries,
      extraTables: { journal_entry_lines: lineRows, ...extraTables },
    }).supabase as unknown as {
      rpc: (name: string, args?: Row) => Promise<unknown>;
    };
  const counted = (entry: Entry) =>
    ["posted", "reversed"].includes(entry.status ?? "posted");
  const isResult = (a: string) => /^[3-8]/.test(a);
  const closingIds = (periodId: string) => {
    const period = data.fiscalPeriods.find((p) => p.id === periodId)!;
    return data.entries
      .filter(
        (e) =>
          e.fiscal_period_id === period.id &&
          (e.status ?? "posted") === "posted" &&
          !e.reverses_id &&
          e.entry_date === period.period_end,
      )
      .filter(({ lines }) => {
        const accounts = lines.map((l) => l.account_number as string);
        const equity = (a: string) => ["2099", "2019", "2069"].includes(a);
        return (
          accounts.every((a) => isResult(a) || equity(a)) &&
          accounts.some(isResult) &&
          accounts.some(equity)
        );
      })
      .map((e) => e.id);
  };
  /** The window's posted lines with a code of their own, summed per account and codes; the IB and the year-end chain left out. */
  const tagged = (args: Row, codesOf: (line: Row) => Row) => {
    const buckets = new Map<string, Row>();
    const period = data.fiscalPeriods.find(
      (p) => p.id === args.p_fiscal_period_id,
    )!;
    for (const e of data.entries) {
      if (!counted(e) || e.fiscal_period_id !== period.id) continue;
      if (
        e.source_type === "year_end" ||
        e.id === period.opening_balance_entry_id
      )
        continue;
      if (args.p_from_date && e.entry_date < args.p_from_date) continue;
      if (args.p_to_date && e.entry_date > args.p_to_date) continue;
      for (const line of e.lines) {
        const codes = codesOf(line);
        if (Object.values(codes).every((code) => code === undefined)) continue;
        const key = JSON.stringify([line.account_number, codes]);
        const bucket = buckets.get(key) ?? {
          account_number: line.account_number,
          ...codes,
          debit: 0,
          credit: 0,
        };
        bucket.debit += line.debit;
        bucket.credit += line.credit;
        buckets.set(key, bucket);
      }
    }
    return [...buckets.values()];
  };
  /** A year's verifikat in registration order: one series, so by number. */
  const registered = (args: Row) =>
    data.entries
      .filter(
        (e) => counted(e) && e.fiscal_period_id === args.p_fiscal_period_id,
      )
      .sort((a, b) => a.voucher_number - b.voucher_number);
  /** jsonb @>. */
  const holds = (tags: Row | undefined, wanted: Row | null) =>
    Object.entries(wanted ?? {}).every(([dim, code]) => tags?.[dim] === code);
  const order = (l: Row) =>
    [l.account_number, l.entry_date, l.voucher_number, l.line_id].join("|");
  /** The year's huvudbok lines in report order (every voucher number has three digits), the fake's being untagged. */
  const huvudbok = (args: Row) =>
    registered(args)
      .filter(
        (e) =>
          e.id !== args.p_exclude_entry_id &&
          !(args.p_from_date && e.entry_date < args.p_from_date) &&
          !(args.p_to_date && e.entry_date > args.p_to_date),
      )
      .flatMap((e) =>
        lineRows
          .filter(
            (l) =>
              l.journal_entry_id === e.id &&
              holds(l.dimensions, args.p_dimensions) &&
              !(
                args.p_account_from && l.account_number < args.p_account_from
              ) &&
              !(args.p_account_to && l.account_number > args.p_account_to),
          )
          .map(({ id: line_id, line_description: _, ...l }) => ({
            line_id,
            ...l,
            entry_date: e.entry_date,
            voucher_series: e.voucher_series ?? null,
            voucher_number: e.voucher_number,
            description: e.description,
            source_type: e.source_type,
          })),
      )
      .sort((a, b) => (order(a) < order(b) ? -1 : 1));
  const rpcs: Record<string, (args: Row) => unknown> = {
    get_general_ledger_lines: huvudbok,
    get_ledger_line_counts: (args) => {
      const counts = new Map<string, number>();
      for (const { account_number: a } of huvudbok(args))
        counts.set(a, (counts.get(a) ?? 0) + 1);
      return [...counts].map(([account_number, line_count]) => ({
        account_number,
        line_count,
      }));
    },
    get_general_ledger_account_page: (args) => {
      const lines = huvudbok({
        ...args,
        p_from_date: null,
        p_account_from: args.p_account_number,
        p_account_to: args.p_account_number,
      });
      const at = lines.findIndex((l) => l.line_id === args.p_after_line_id);
      const early = (l: Row) => l.entry_date < (args.p_from_date ?? "");
      const first = at >= 0 ? at + 1 : lines.filter(early).length;
      const before = lines.slice(0, first);
      return {
        before_debit: before.reduce((sum, l) => sum + l.debit_amount, 0),
        before_credit: before.reduce((sum, l) => sum + l.credit_amount, 0),
        lines: lines.slice(first, first + args.p_limit),
      };
    },
    acquire_sie_period_read: () => "token",
    finish_sie_period_read: () => null,
    result_closing_entry_ids: (args) => closingIds(args.p_fiscal_period_id),
    latest_posted_vouchers: (args) => {
      const last = new Map<string, number>();
      for (const e of data.entries) {
        if (!counted(e) || e.fiscal_period_id !== args.p_fiscal_period_id)
          continue;
        if (args.p_from_date && e.entry_date < args.p_from_date) continue;
        if (e.entry_date > args.p_to_date) continue;
        const series = e.voucher_series ?? "A";
        last.set(series, Math.max(last.get(series) ?? 0, e.voucher_number));
      }
      return [...last].map(([voucher_series, last_number]) => ({
        voucher_series,
        last_number,
      }));
    },
    get_journal_register_page: (args) =>
      registered(args)
        .map((e) => ({
          ...e,
          lines: lineRows
            .filter((l) => l.journal_entry_id === e.id)
            .sort((a, b) =>
              `${a.account_number}${a.id}` < `${b.account_number}${b.id}`
                ? -1
                : 1,
            ),
        }))
        .filter(
          (e) =>
            args.p_after_number === null ||
            e.voucher_number > args.p_after_number,
        )
        .slice(0, args.p_limit),
    get_journal_register_totals: (args) => {
      const lines = registered(args).flatMap((e) => e.lines);
      return {
        total_entries: registered(args).length,
        total_debit: lines.reduce((sum, l) => sum + l.debit, 0),
        total_credit: lines.reduce((sum, l) => sum + l.credit, 0),
      };
    },
    get_dimension_pnl_buckets: (args) =>
      tagged(args, (line) => ({ code: line.dimensions?.[args.p_dim_no] })),
    get_dimension_cross_buckets: (args) =>
      tagged(args, (line) =>
        isResult(line.account_number)
          ? {
              code_a: line.dimensions?.[args.p_dim_a],
              code_b: line.dimensions?.[args.p_dim_b],
            }
          : {},
      ),
    get_entries_with_account_lines: (args) =>
      data.entries
        .filter(
          (e) =>
            args.p_statuses.includes(e.status ?? "posted") &&
            e.entry_date >= args.p_start &&
            e.entry_date <= args.p_end,
        )
        .map((e) => ({
          source_id: null,
          reverses_id: null,
          correction_of_id: null,
          voucher_series: "A",
          status: "posted",
          ...e,
          lines: lineRows
            .filter(
              (l) =>
                l.journal_entry_id === e.id &&
                args.p_accounts.includes(l.account_number),
            )
            .sort((a, b) =>
              a.account_number < b.account_number
                ? -1
                : a.account_number > b.account_number
                  ? 1
                  : a.id < b.id
                    ? -1
                    : 1,
            ),
        }))
        .filter((e) => e.lines.length > 0)
        .sort((a, b) => (a.id < b.id ? -1 : 1)),
  };
  const fake = fakeOf(data.entries);
  const answer = fake.rpc.bind(fake);
  fake.rpc = (name, args = {}) => {
    if (rpcs[name])
      return Promise.resolve({ data: rpcs[name](args), error: null });
    if (name === "get_trial_balance_aggregates" && args.p_dimensions) {
      const { p_dimensions, ...rest } = args;
      const own = data.entries.map((e) => ({
        ...e,
        lines: e.lines.filter((l) => holds(l.dimensions, p_dimensions)),
      }));
      return fakeOf(own).rpc(name, rest);
    }
    // The fake leaves out only a linked closing entry; the SQL every one that moved the result.
    if (
      name === "get_trial_balance_aggregates" &&
      args.p_closing_mode === "exclude-final"
    ) {
      const closing = closingIds(args.p_fiscal_period_id);
      return fakeOf(data.entries.filter((e) => !closing.includes(e.id))).rpc(
        name,
        args,
      );
    }
    return answer(name, args);
  };
  return { supabase: fake as never, lineRows };
}

// ── One company, two years ────────────────────────────────────────────────────────────────────────────────────────

const FP25 = id("f", 2025);
const FP26 = id("f", 2026);
const IB25 = id("e", 1);
const IB26 = id("e", 100);

let voucher = 0;
const entry = (
  n: number,
  entry_date: string,
  description: string,
  source_type: string,
  lines: Line[],
  extra: Row = {},
): Entry => ({
  id: id("e", n),
  entry_date,
  voucher_series: "A",
  voucher_number: ++voucher,
  description,
  source_type,
  status: "posted",
  fiscal_period_id: entry_date < "2026" ? FP25 : FP26,
  lines: lines.map(([account_number, debit, credit, dimensions, text]) => ({
    account_number,
    debit,
    credit,
    dimensions,
    text,
  })),
  ...extra,
});

const AR_ON_IB = 12500;
const books = (): Entry[] => {
  voucher = 100; // Three digits each: the fake orders them as text.
  return [
    entry(1, "2025-01-01", "Ingående balans", "opening_balance", [
      ["1930", 150000, 0],
      ["1220", 80000, 0],
      ["1229", 0, 20000],
      ["2081", 0, 50000],
      ["2350", 0, 100000],
      ["2091", 0, 60000],
    ]),
    entry(2, "2025-02-10", "Försäljning", "manual", [
      ["1510", 125000, 0],
      ["3001", 0, 100000, { 1: "Å1", 6: "P1" }],
      ["2611", 0, 25000],
    ]),
    entry(3, "2025-03-10", "Inbetalning", "manual", [
      ["1930", 112500, 0],
      ["1510", 0, 112500],
    ]),
    entry(4, "2025-04-01", "Amortering och ränta", "manual", [
      ["2350", 10000, 0],
      ["8410", 1234.56, 0],
      ["1930", 0, 11234.56],
    ]),
    entry(5, "2025-12-31", "Avskrivning", "year_end", [
      ["7832", 16000, 0],
      ["1229", 0, 16000],
    ]),
    entry(6, "2025-12-31", "Skatt", "year_end", [
      ["8910", 17000, 0],
      ["2512", 0, 17000],
    ]),
    entry(7, "2025-12-31", "Resultatavslut", "year_end", [
      ["3001", 100000, 0],
      ["8410", 0, 1234.56],
      ["7832", 0, 16000],
      ["8910", 0, 17000],
      ["2099", 0, 65765.44],
    ]),
    entry(100, "2026-01-01", "Ingående balans", "opening_balance", [
      ["1930", 251265.44, 0],
      ["1510", AR_ON_IB, 0],
      ["1220", 80000, 0],
      ["1229", 0, 36000],
      ["2081", 0, 50000],
      ["2350", 0, 90000],
      ["2091", 0, 60000],
      ["2099", 0, 65765.44],
      ["2512", 0, 17000],
      ["2611", 0, 25000],
    ]),
    entry(101, "2026-01-15", 'Sålt "special" \\ rabatt\r\nrad två', "manual", [
      ["1510", 125000, 0],
      ["3001", 0, 60000, { 1: "Å1", 6: "P1" }, 'Text "a" \\ b'],
      ["3001", 0, 40000, { 1: "Z9", 6: "Öl", 21: "M1" }],
      ["2611", 0, 25000],
    ]),
    entry(102, "2026-01-20", "Kontorsmaterial", "manual", [
      ["6110", 800.4, 0, { 1: "A2" }],
      ["6110", 100.1, 0, { 1: "A2", 7: "Eva" }],
      ["2641", 225.13, 0],
      ["2440", 0, 1125.63],
    ]),
    // EU sales: the engine's own, one behind a payment, one with nobody behind it.
    entry(
      110,
      "2026-02-05",
      "Kundfaktura 2001",
      "invoice_created",
      [
        ["1510", 40000.6, 0],
        ["3308", 0, 40000.6],
      ],
      { source_id: id("a", 1) },
    ),
    entry(111, "2026-02-10", "Importerad försäljning", "import", [
      ["1930", 9000, 0],
      ["3108", 0, 9000],
    ]),
    entry(112, "2026-02-11", "Konsult utomlands", "manual", [
      ["1930", 5000, 0],
      ["3308", 0, 5000],
    ]),
    entry(
      113,
      "2026-02-12",
      "Kundfaktura 2003",
      "invoice_created",
      [
        ["1510", 7000, 0],
        ["3308", 0, 7000],
      ],
      { source_id: id("a", 3), status: "reversed" },
    ),
    entry(
      114,
      "2026-02-12",
      "Storno av kundfaktura 2003",
      "storno",
      [
        ["1510", 0, 7000],
        ["3308", 7000, 0],
      ],
      { reverses_id: id("e", 113) },
    ),
    entry(
      115,
      "2026-02-15",
      "Kundfaktura 2004",
      "invoice_created",
      [
        ["1510", 3000, 0],
        ["3107", 0, 3000],
      ],
      { source_id: id("a", 4) },
    ),
    entry(116, "2026-02-20", "Samlad betalning", "manual", [
      ["1930", 2000, 0],
      ["3308", 0, 2000],
    ]),
    entry(
      117,
      "2026-02-21",
      "Kundfaktura 2005",
      "invoice_created",
      [
        ["1510", 1500, 0],
        ["3308", 0, 1500],
      ],
      { source_id: id("a", 5) },
    ),
    // Reverse charge purchase, and sales on accounts of the company's own.
    entry(120, "2026-02-25", "Molntjänst", "manual", [
      ["4535", 1000, 0, { 6: "P1" }],
      ["2645", 250, 0],
      ["2614", 0, 250],
      ["2440", 0, 1000],
    ]),
    entry(121, "2026-02-26", "Egna intäktskonton", "manual", [
      ["1930", 6340, 0],
      ["3045", 0, 2000],
      ["3990", 0, 1500],
      ["3740", 0, 0.5],
      ["2611", 0, 500],
      ["2621", 0, 300],
      ["3099", 0, 2039.5],
    ]),
    // Financing, investing, tax and exchange differences.
    entry(130, "2026-03-01", "Nytt lån och amortering", "manual", [
      ["1930", 50000, 0],
      ["2350", 0, 50000],
    ]),
    entry(131, "2026-03-31", "Amortering", "manual", [
      ["2350", 20000, 0],
      ["8410", 2500.25, 0],
      ["2960", 0, 500.25],
      ["1930", 0, 22000],
    ]),
    entry(132, "2026-04-02", "Ny maskin", "manual", [
      ["1210", 40000, 0],
      ["2641", 10000, 0],
      ["1930", 0, 50000],
    ]),
    entry(133, "2026-05-05", "Såld inventarie", "manual", [
      ["1930", 30000, 0],
      ["1229", 15000, 0],
      ["1220", 0, 30000],
      ["3973", 0, 15000],
    ]),
    entry(134, "2026-05-10", "Skatteinbetalning", "manual", [
      ["2512", 17000, 0],
      ["1930", 0, 17000],
    ]),
    entry(135, "2026-05-20", "Omvärdering valutakonto", "manual", [
      ["1933", 300, 0],
      ["3960", 0, 300],
    ]),
    entry(136, "2026-05-21", "Spärrade medel och depåkonto", "manual", [
      ["1974", 5000, 0],
      ["1880", 7000, 0],
      ["1930", 0, 12000],
    ]),
    entry(137, "2026-06-01", "Utdelning och tillskott", "manual", [
      ["2099", 65765.44, 0],
      ["2091", 0, 45765.44],
      ["2898", 0, 20000],
    ]),
    entry(138, "2026-06-15", "Utbetald utdelning", "manual", [
      ["2898", 20000, 0],
      ["1930", 0, 20000],
    ]),
    entry(139, "2026-06-20", "Tillskott", "manual", [
      ["1930", 10000, 0],
      ["2093", 0, 10000],
    ]),
    entry(140, "2026-06-30", "Fastighetsskatt och preliminärskatt", "manual", [
      ["5191", 900, 0],
      ["2513", 0, 900],
      ["2518", 4000, 0],
      ["1630", 0, 4000],
      ["1630", 6000, 0],
      ["1930", 0, 6000],
    ]),
    entry(141, "2026-07-01", "Räntor och utdelningar", "manual", [
      ["1930", 700, 0],
      ["8310", 0, 400],
      ["8210", 0, 300],
    ]),
    entry(142, "2026-07-10", "Okänt skattekonto", "manual", [
      ["2519", 0, 111],
      ["1930", 111, 0],
    ]),
    entry(143, "2026-07-20", "Bankgiroinbetalning", "manual", [
      ["1930", 65000, 0],
      ["1510", 0, 65000],
    ]),
    // A konstaterad kundförlust and a recovery.
    entry(150, "2026-08-10", "Kundförlust", "manual", [
      ["6351", 8000, 0],
      ["2611", 2000, 0],
      ["1510", 0, 10000],
    ]),
    entry(151, "2026-09-10", "Återvunnen kundfordran", "manual", [
      ["1930", 1250, 0],
      ["2611", 0, 250],
      ["3950", 0, 1000],
    ]),
    entry(160, "2026-12-31", "Avskrivning", "year_end", [
      ["7832", 12000, 0],
      ["1229", 0, 12000],
    ]),
    entry(161, "2026-12-31", "Årets resultat", "year_end", [
      ["8999", 1000, 0],
      ["2099", 0, 1000],
    ]),
  ];
};

const CHART: Row[] = [
  ["1210", "Maskiner"],
  ["1220", "Inventarier"],
  ["1229", "Ack avskrivningar inventarier"],
  ["1510", "Kundfordringar", { sru_code: "7251" }],
  ["1630", "Skattekonto"],
  ["1880", "Andra kortfristiga placeringar"],
  ["1930", "Företagskonto"],
  ["1933", "Valutakonto"],
  ["1974", "Spärrade bankmedel"],
  ["2081", "Aktiekapital"],
  ["2091", "Balanserad vinst"],
  ["2093", "Erhållna aktieägartillskott"],
  ["2099", "Årets resultat"],
  ["2350", "Banklån"],
  ["2440", "Leverantörsskulder"],
  ["2512", "Beräknad inkomstskatt"],
  ["2513", "Fastighetsskatt"],
  ["2518", "Betald F-skatt"],
  ["2519", "Övrig skatt"],
  ["2611", "Utgående moms 25 %"],
  ["2614", "Utgående moms omvänd 25 %"],
  ["2621", "Utgående moms 12 %"],
  ["2641", "Ingående moms"],
  ["2645", "Beräknad ingående moms"],
  ["2898", "Outtagen vinstutdelning"],
  ["2960", "Upplupna räntekostnader"],
  ["3001", "Försäljning 25 %"],
  ["3045", "Butik moms 25 %"],
  ["3099", "Uthyrning av lager"],
  ["3107", "Trepartshandel"],
  ["3108", "Varor EU"],
  ["3308", "Tjänster EU"],
  ["3740", "Öresutjämning"],
  ["3950", "Återvunna kundfordringar"],
  ["3960", "Valutakursvinster"],
  ["3973", "Vinst inventarier"],
  ["3990", "Uthyrning", { default_vat_treatment: "reduced_12" }],
  ["4535", "Tjänster EU 25 %"],
  ["5191", "Fastighetsskatt"],
  ["6110", 'Kontors"material"'],
  ["6351", "Konstaterade kundförluster"],
  ["7832", "Avskrivningar inventarier"],
  ["8210", "Utdelning"],
  ["8310", "Ränteintäkter"],
  ["8410", "Räntekostnader"],
  ["8910", "Skatt"],
  ["8999", "Årets resultat"],
].map(([account_number, account_name, extra]) => ({
  account_number,
  account_name,
  account_class: Number((account_number as string)[0]),
  is_active: true,
  sru_code: null,
  default_vat_treatment: null,
  default_vat_rate: null,
  vat_box: null,
  ...(extra as Row | undefined),
}));

const customer = (n: number, extra: Row): Row => ({
  id: id("b", n),
  name: `Kund ${n}`,
  country: "DE",
  vat_number: `DE12345678${n}`,
  vat_number_validated: true,
  vat_number_validated_at: "2090-01-01T00:00:00+00:00",
  ...extra,
});
const CUSTOMERS = [
  customer(1, { name: "Älg GmbH" }),
  customer(2, {
    name: "Agora",
    country: "GR",
    vat_number: "el 999 888 777",
    vat_number_validated: false,
    vat_number_validated_at: null,
  }),
  customer(3, { country: "NO", vat_number: null }),
  customer(4, { country: "Danmark", vat_number: "SE99887766" }),
  customer(5, { country: null, vat_number: "FI12345678" }),
];
const invoice = (
  n: number,
  buyer: number,
  invoice_date: string,
  total: number,
  extra: Row = {},
): Row => ({
  id: id("a", n),
  customer_id: id("b", buyer),
  customer: CUSTOMERS[buyer - 1],
  invoice_number: String(2000 + n),
  invoice_date,
  due_date: invoice_date.replace(
    /-(\d\d)-/,
    (_, m) => `-${String(Number(m) + 1).padStart(2, "0")}-`,
  ),
  currency: "SEK",
  exchange_rate: null,
  subtotal: total,
  vat_amount: 0,
  total,
  paid_amount: 0,
  remaining_amount: total,
  paid_at: null,
  status: "sent",
  document_type: "invoice",
  credited_invoice_id: null,
  journal_entry_id: null,
  ...extra,
});
const INVOICES = [
  invoice(1, 1, "2026-02-05", 40000.6, { due_date: "2026-03-07" }),
  invoice(2, 2, "2026-02-01", 9000, {
    status: "paid",
    paid_amount: 9000,
    remaining_amount: 0,
    paid_at: "2026-08-10T00:00:00+00:00",
  }),
  invoice(3, 1, "2026-02-12", 7000, { status: "cancelled" }),
  invoice(4, 3, "2026-02-15", 3000),
  invoice(5, 4, "2026-02-21", 1500, {
    status: "partially_paid",
    paid_amount: 500,
    remaining_amount: 1000,
  }),
  invoice(6, 1, "2026-02-18", 1200, {
    status: "paid",
    paid_amount: 1200,
    remaining_amount: 0,
    paid_at: "2026-02-20T00:00:00+00:00",
  }),
  invoice(7, 2, "2026-02-18", 800, {
    status: "paid",
    paid_amount: 800,
    remaining_amount: 0,
    paid_at: "2026-02-20T00:00:00+00:00",
  }),
  invoice(8, 5, "2026-05-10", 100, { currency: "EUR", exchange_rate: 11.123 }),
  invoice(9, 5, "2026-05-10", 250, { currency: "USD" }),
];
const paid = (n: number, invoiceN: number, amount: number, extra: Row) => ({
  id: id("d", n),
  invoice_id: id("a", invoiceN),
  amount,
  payment_date: "2026-02-20",
  currency: "SEK",
  journal_entry_id: null,
  invoices: { status: INVOICES[invoiceN - 1].status },
  ...extra,
});
const PAYMENTS = [
  paid(1, 2, 9000, {
    payment_date: "2026-02-10",
    journal_entry_id: id("e", 111),
  }),
  paid(2, 6, 1200, { journal_entry_id: id("e", 116) }),
  paid(3, 7, 800, { journal_entry_id: id("e", 116) }),
  paid(4, 5, 500, { payment_date: "2026-06-05" }),
];
const WRITE_OFFS: Row[] = [
  {
    id: id("7", 1),
    invoice_id: id("a", 1),
    kind: "confirmed",
    entry_date: "2026-08-10",
    journal_entry_id: id("e", 150),
    amount: 10000,
    net_amount: 8000,
    vat_amount: 2000,
    vat_by_rate: [
      { rate: 25, base: 6000, vat: 1500, account: "2611" },
      { rate: 25, base: 2000, vat: 500, account: "2612" },
    ],
    reverses_id: null,
  },
  {
    id: id("7", 2),
    invoice_id: id("a", 1),
    kind: "recovered",
    entry_date: "2026-09-10",
    journal_entry_id: id("e", 151),
    amount: 1250,
    net_amount: 1000,
    vat_amount: 250,
    vat_by_rate: [{ rate: 25, base: 1000, vat: 250, account: "2611" }],
    reverses_id: null,
  },
];
const SUPPLIERS = [
  { id: id("9", 1), name: "Kontorsbolaget" },
  { id: id("9", 2), name: "Cloud Ltd" },
];
const supplierInvoice = (
  n: number,
  supplier: number,
  invoice_date: string,
  due_date: string,
  total: number,
  extra: Row = {},
): Row => ({
  id: id("8", n),
  supplier_id: id("9", supplier),
  supplier: SUPPLIERS[supplier - 1],
  arrival_number: n,
  supplier_invoice_number: `L${n}`,
  invoice_date,
  due_date,
  currency: "SEK",
  exchange_rate: null,
  total,
  paid_amount: 0,
  remaining_amount: total,
  paid_at: null,
  status: "approved",
  is_credit_note: false,
  credited_invoice_id: null,
  ...extra,
});
const SUPPLIER_INVOICES = [
  supplierInvoice(1, 1, "2026-01-20", "2026-02-19", 1125.63),
  supplierInvoice(2, 2, "2026-02-25", "2026-05-25", 1000, {
    currency: "EUR",
    exchange_rate: 11.5,
  }),
  supplierInvoice(3, 1, "2026-04-01", "2026-07-15", 600, {
    status: "paid",
    paid_amount: 600,
    remaining_amount: 0,
    paid_at: "2026-10-01T00:00:00+00:00",
  }),
];
const DIMENSIONS: Row[] = [
  {
    id: id("6", 1),
    sie_dim_no: 1,
    parent_sie_dim_no: null,
    name: "Kostnadsställe",
  },
  { id: id("6", 6), sie_dim_no: 6, parent_sie_dim_no: null, name: "Projekt" },
  {
    id: id("6", 22),
    sie_dim_no: 22,
    parent_sie_dim_no: 30,
    name: "Delprojekt",
  },
];
const DIMENSION_VALUES: Row[] = [
  { dimension_id: id("6", 1), code: "Å1", name: "Åre" },
  { dimension_id: id("6", 1), code: "Z9", name: "Zürich" },
  { dimension_id: id("6", 6), code: "P1", name: 'Projekt "ett"' },
  { dimension_id: id("6", 22), code: "D1", name: "Del 1" },
];
const PERIODS: Row[] = [
  {
    id: FP25,
    name: "2025",
    period_start: "2025-01-01",
    period_end: "2025-12-31",
    opening_balance_entry_id: IB25,
    previous_period_id: null,
  },
  {
    id: FP26,
    name: "2026",
    period_start: "2026-01-01",
    period_end: "2026-12-31",
    opening_balance_entry_id: IB26,
    previous_period_id: FP25,
  },
];

const owned = (rows: Row[]) =>
  rows.map((row) => ({ company_id: CO, ...row }) as Row);

/** run.mjs takes an object reached twice for a cycle: the reports share some. */
function unshared<T>(value: T): T {
  if (Array.isArray(value)) return value.map(unshared) as T;
  if (value === null || typeof value !== "object") return value;
  return Object.fromEntries(
    Object.entries(value).map(([key, v]) => [key, unshared(v)]),
  ) as T;
}

const REGISTERS: Record<string, Row[]> = {
  chart_of_accounts: CHART,
  customers: CUSTOMERS,
  invoices: INVOICES,
  invoice_payments: PAYMENTS,
  invoice_write_offs: WRITE_OFFS,
  suppliers: SUPPLIERS,
  supplier_invoices: SUPPLIER_INVOICES,
  dimensions: DIMENSIONS,
  dimension_values: DIMENSION_VALUES,
};

export async function companyReports() {
  const entries = books();
  const tables = REGISTERS;
  const { supabase, lineRows } = ledger(
    { fiscalPeriods: PERIODS, chart: CHART, entries },
    {
      ...Object.fromEntries(
        Object.entries(tables).map(([t, r]) => [t, owned(r)]),
      ),
      companies: [{ id: CO, entity_type: "aktiebolag" }],
    },
  );
  // Before the generators run: they hang their entries on the rows they read.
  const lines = unshared(lineRows);
  const sie = async (
    fiscal_period_id: string,
    exclude_year_end_closing = false,
  ) =>
    (
      await generateSIEExport(supabase, CO, {
        fiscal_period_id,
        company_name: 'Bolaget "Å" AB',
        org_number: "5566778899",
        program_name: "Fortknox",
        exclude_year_end_closing,
      })
    ).replace(/^#GEN \d+/m, "#GEN");
  const ps = async (type: "monthly" | "quarterly", period: number) =>
    reconcilePsAgainstVatDeclaration(
      supabase,
      CO,
      await generatePeriodiskSammanstallning(supabase, CO, type, 2026, period),
    );
  const vat = async (
    type: "monthly" | "quarterly" | "yearly",
    year: number,
    period: number,
    fp?: string,
  ) => {
    // The fake counts no verifikat per source type: those two counts are the SQL's, tested where it is.
    const {
      invoiceCount: _i,
      transactionCount: _t,
      ...declared
    } = await calculateVatDeclaration(
      supabase,
      CO,
      type,
      year,
      period,
      fp ? { fiscalPeriodId: fp } : undefined,
    );
    return declared;
  };
  const pagesOf1930 = async () => {
    const pages = [];
    let after: GeneralLedgerCursor | undefined;
    do {
      const page = await generateGeneralLedgerAccountPage(
        supabase,
        CO,
        FP26,
        "1930",
        { after, limit: 4 },
      );
      pages.push(page);
      after = page.next ?? undefined;
    } while (after);
    return pages;
  };
  const arranged = (options: Row) =>
    generateGeneralLedgerArrangedPage(supabase, CO, FP26, "1930", {
      ...options,
      sort: parseLedgerRowSort(options.sort),
    });
  const registerPages = async () => {
    const pages = [];
    let after: JournalRegisterCursor | undefined;
    do {
      const page = await generateJournalRegisterPage(supabase, CO, FP26, {
        after,
        limit: 6,
      });
      pages.push(page);
      after = page.next ?? undefined;
    } while (after);
    return pages;
  };
  const window = { fromDate: "2026-02-01", toDate: "2026-06-30" };
  const reports = {
    general_ledger: await generateGeneralLedger(supabase, CO, FP26),
    general_ledger_first_year: await generateGeneralLedger(supabase, CO, FP25),
    general_ledger_window: await generateGeneralLedger(
      supabase,
      CO,
      FP26,
      "1500",
      "3999",
      window,
    ),
    general_ledger_project: await generateGeneralLedger(
      supabase,
      CO,
      FP26,
      undefined,
      undefined,
      { dimensions: { "6": "P1" } },
    ),
    general_ledger_overview: await generateGeneralLedgerOverview(
      supabase,
      CO,
      FP26,
    ),
    general_ledger_overview_window: await generateGeneralLedgerOverview(
      supabase,
      CO,
      FP26,
      "1500",
      "3999",
      window,
    ),
    general_ledger_overview_project: await generateGeneralLedgerOverview(
      supabase,
      CO,
      FP26,
      undefined,
      undefined,
      { ...window, dimensions: { "6": "P1" } },
    ),
    general_ledger_account_pages: await pagesOf1930(),
    general_ledger_arranged: await arranged({
      sort: "credit_desc",
      offset: 2,
      limit: 5,
    }),
    general_ledger_arranged_search: await arranged({
      ...window,
      sort: "date_desc",
      search: "2026-02",
    }),
    journal_register: await generateJournalRegister(supabase, CO, FP26),
    journal_register_pages: await registerPages(),
    income_statement: await generateIncomeStatement(supabase, CO, FP26),
    income_statement_first_year: await generateIncomeStatement(
      supabase,
      CO,
      FP25,
    ),
    income_statement_window: await generateIncomeStatement(
      supabase,
      CO,
      FP26,
      window,
    ),
    income_statement_project: await generateIncomeStatement(
      supabase,
      CO,
      FP26,
      { dimensions: { "6": "P1" } },
    ),
    ar_ledger: await generateARLedger(supabase, CO, "2026-07-31"),
    supplier_ledger: await generateSupplierLedger(supabase, CO, "2026-07-31"),
    balansrapport: await generateBalansrapport(supabase, CO, FP26),
    balansrapport_window: await generateBalansrapport(supabase, CO, FP26, {
      fromDate: "2026-03-01",
      toDate: "2026-06-30",
    }),
    resultatrapport: await generateResultatrapport(supabase, CO, FP26),
    resultatrapport_window: await generateResultatrapport(supabase, CO, FP26, {
      fromDate: "2026-02-01",
      toDate: "2026-02-28",
    }),
    dimension_pnl_1: await generateDimensionPnl(supabase, CO, FP26, "1"),
    dimension_pnl_6: await generateDimensionPnl(supabase, CO, FP26, "6"),
    dimension_pnl_21: await generateDimensionPnl(supabase, CO, FP26, "21"),
    dimension_cross: await generateDimensionCross(supabase, CO, FP26, {
      dimA: "1",
      dimB: "6",
    }),
    dimension_cross_range: await generateDimensionCross(supabase, CO, FP26, {
      dimA: "6",
      dimB: "21",
      accountFrom: "3000",
      accountTo: "4999",
      fromDate: "2026-01-01",
      toDate: "2026-02-28",
    }),
    continuity: await validateBalanceContinuity(supabase, CO, FP26),
    continuity_first_year: await validateBalanceContinuity(supabase, CO, FP25),
    kassaflodesanalys: await generateKassaflodesanalysWithStatement(
      supabase,
      CO,
      FP26,
      { includePreviousYear: true },
    ),
    sie: await sie(FP26),
    sie_without_closing: await sie(FP26, true),
    sie_first_year: await sie(FP25),
    sie_first_year_without_closing: await sie(FP25, true),
    vat_february: await vat("monthly", 2026, 2),
    vat_q3: await vat("quarterly", 2026, 3),
    vat_year: await vat("yearly", 2026, 1, FP26),
    ps_february: await ps("monthly", 2),
    ps_q1: await ps("quarterly", 1),
    ps_empty: await ps("monthly", 11),
  };
  return unshared({
    data: {
      periods: PERIODS,
      entries: entries.map(({ lines: _, ...e }) => e),
      lines,
      tables: Object.fromEntries(
        Object.entries(tables).map(([t, rows]) => [
          t,
          rows.map(
            ({ customer: _c, supplier: _s, invoices: _i, ...row }) => row,
          ),
        ]),
      ),
    },
    reports,
  });
}

// ── The full archive ──────────────────────────────────────────────────────────────────────────────────────────────

/** A stored ZIP's files in their order: name and bytes, read off the local headers. */
function unzipped(zip: ArrayBuffer): [string, Buffer][] {
  const bytes = Buffer.from(zip);
  const files: [string, Buffer][] = [];
  for (let at = 0; bytes.readUInt32LE(at) === 0x04034b50; ) {
    const name = at + 30;
    const extra = name + bytes.readUInt16LE(at + 26);
    const data = extra + bytes.readUInt16LE(at + 28);
    const end = data + bytes.readUInt32LE(at + 18);
    files.push([
      bytes.toString("utf8", name, extra),
      bytes.subarray(data, end),
    ]);
    at = end;
  }
  return files;
}

/**
 * companyReports' company with `tables` of its own (documents, attachments, SIE imports), archived. A stored object is its key's
 * text; a key in `gone` cannot be read. The pärm, the systemdokumentation snapshot, the history and the master data are answered
 * elsewhere: the fake lacks what they read.
 */
export async function fullArchive(
  tables: Record<string, Row[]>,
  gone: string[],
  options: FullArchiveOptions,
) {
  const entries = books();
  const voucher = new Map(entries.map((e) => [e.id, e]));
  const { supabase } = ledger(
    { fiscalPeriods: PERIODS, chart: CHART, entries },
    {
      ...Object.fromEntries(
        Object.entries({ ...REGISTERS, ...tables }).map(([t, r]) => [
          t,
          owned(r),
        ]),
      ),
      document_attachments: owned(tables.document_attachments ?? []).map(
        (d) => ({
          ...d,
          journal_entries: d.journal_entry_id
            ? {
                voucher_number: voucher.get(d.journal_entry_id)!.voucher_number,
                voucher_series:
                  voucher.get(d.journal_entry_id)!.voucher_series ?? "A",
                entry_date: voucher.get(d.journal_entry_id)!.entry_date,
              }
            : null,
        }),
      ),
      companies: [{ id: CO, entity_type: "aktiebolag" }],
    },
  );
  const { rpc } = supabase as { rpc: (name: string, args: Row) => unknown };
  const none = {
    order: () => none,
    range: async () => ({ data: [], error: null }),
  };
  Object.assign(supabase, {
    rpc: (name: string, args: Row) =>
      name === "export_invoice_delivery_evidence" ? none : rpc(name, args),
    storage: {
      from: (bucket: string) => ({
        download: async (path: string) =>
          gone.includes(path)
            ? { data: null, error: { message: "Object not found" } }
            : { data: new Blob([`${bucket}/${path}`]), error: null },
      }),
    },
  });
  const files = unzipped(await generateFullArchive(supabase, CO, options));
  return files
    .filter(
      ([name]) =>
        !/bokslutsbilagor|systemdokumentation|behandlingshistorik|^data\//.test(
          name,
        ),
    )
    .map(([name, data]) => [
      name,
      data
        .toString("utf8")
        .replace(/^#GEN \d+/m, "#GEN")
        .replace(/^Skapad: .*$/m, "Skapad:"),
    ]);
}

/** The bytes writeZip makes of the entries, base64, with the ZIP64 thresholds lowered when given. */
export async function zipBytes(
  files: [string, string][],
  date: Date,
  zip64From?: { uint32: number; uint16: number },
) {
  const entries = files.map(([name, data]) => ({
    name,
    data: Buffer.from(data, "base64"),
  }));
  const zip = await collectBytes(writeZip(entries, { date, zip64From }));
  return Buffer.from(zip).toString("base64");
}

/** An array as deflatedJsonArray's parts write it: JSON.stringify(array, null, 2). */
export async function jsonText(array: unknown[]) {
  const folder = ArchiveFolder.root();
  folder.file(
    "a.json",
    await deflatedJsonArray(async (push) => {
      for (const value of array) push(value);
    }),
  );
  return unzipped(await collectBytes(folder.zip()))[0][1].toString("utf8");
}

// ── Kassaflödesanalys over generated years ────────────────────────────────────────────────────────────────────────

export async function cashFlow(
  period: Row,
  entries: Entry[],
  extraLikvidaMedelAccounts: string[],
) {
  const chart = [
    ...new Set(
      entries.flatMap((e) => e.lines.map((l) => l.account_number as string)),
    ),
  ]
    .sort()
    .map((a) => ({
      account_number: a,
      account_name: a,
      account_class: Number(a[0]),
    }));
  const { supabase } = ledger({ fiscalPeriods: [period], chart, entries });
  try {
    const report = await generateKassaflodesanalysWithStatement(
      supabase,
      CO,
      period.id,
      { extraLikvidaMedelAccounts },
    );
    return { report: unshared(report) };
  } catch (error) {
    return { refused: (error as { code?: string }).code ?? null };
  }
}

// ── Pure parts ────────────────────────────────────────────────────────────────────────────────────────────────────

/** The rows' own positions, in every arrangement: a sort and a search can only move and drop them. */
export const arrangeRows = (
  rows: Row[],
  sort: string | null,
  search: string,
) => {
  const at = rows.map((row, position) => ({ ...row, position }));
  const { rows: made, matched } = arrangeLedgerRows(at as never[], {
    sort: parseLedgerRowSort(sort),
    search,
  });
  return { positions: made.map((r: Row) => r.position), matched };
};

export const dateRange = (query: string, period: Row) =>
  parseReportDateRange(new URLSearchParams(query), period as never);

export const ledgerAsOf = (value: unknown, now: Date) =>
  parseLedgerAsOfDate(value, now);

export const outstanding = (
  invoice: Row,
  total: number,
  live: number,
  facts: Row[] | null,
  creditedAfter: string[],
  asOf: string,
) => {
  const payments = facts
    ? paymentsAsOfFromFacts(facts as never)
    : { paidThrough: new Map(), hasRows: new Set<string>() };
  return resolveOutstandingAsOf(
    invoice as never,
    total,
    live,
    { ...payments, creditedAfter: new Set(creditedAfter) } as never,
    asOf,
  );
};

export const class8 = (accounts: string[]) => ({
  of: accounts.map((a) => class8GroupOf(a).key),
  blocks: splitClass8(accounts, (a) => a),
});

export const kpiFigures = (rows: Row[], accounts: string[]) => {
  const statement = buildIncomeStatementFromRows(rows as never);
  return {
    gross_margin: calculateGrossMargin(statement),
    expense_ratio: calculateExpenseRatio(statement),
    cash_position: calculateCashPosition(rows as never),
    cash_position_of: calculateCashPosition(rows as never, accounts),
    vat_liability: calculateVatLiability(rows as never),
    vat_liability_of: calculateVatLiability(rows as never, accounts),
  };
};

export const suppliersAndDays = (rows: Row[], totals: Row) => ({
  suppliers: aggregateTopSuppliers(rows as never),
  days: averagePaymentDays(totals as never),
});

export const pnlMeasure = (report: Row, measure: DimensionPnlMeasure) =>
  dimensionPnlMeasure(report as never, measure);

export const salaryJournal = (employees: { sre: Row; run: Row }[]) => {
  const rows = employees.map(({ sre, run }) =>
    toSalaryJournalRow(sre, run as never),
  );
  return {
    rows,
    totals: salaryJournalTotals(rows),
    groups: salaryJournalGroupTotals(rows),
  };
};

/** The cells, formats and widths of a workbook as its reader sees them. */
export async function workbook(
  name: string,
  columns: Row[],
  rows: unknown[][],
) {
  const XLSX = createRequire(resolve(process.cwd(), "package.json"))("xlsx");
  const buffer = await reportToWorkbook([
    {
      name,
      columns: columns as never,
      rows,
      mapRow: (r: unknown) => r as never,
    },
  ]);
  const book = XLSX.read(buffer, { cellNF: true, cellStyles: true });
  const sheet = book.Sheets[book.SheetNames[0]];
  const cells: Record<string, unknown> = {};
  for (const [ref, cell] of Object.entries(sheet))
    if (!ref.startsWith("!") && (cell as Row).v !== undefined)
      cells[ref] = {
        v: (cell as Row).v,
        t: (cell as Row).t,
        z: (cell as Row).z,
      };
  return {
    sheet: book.SheetNames[0],
    cells,
    widths: (sheet["!cols"] ?? []).map((c: Row) => c.wch),
  };
}

/** The text of a register's CSV export. */
export const workbookCsv = async (columns: Row[], rows: unknown[][]) => {
  const spec = {
    name: "Register",
    columns: columns as never,
    rows,
    mapRow: (r: unknown) => r as never,
  };
  return (await reportToWorkbook([spec], { bookType: "csv" })).toString("utf8");
};

export const filenames = (slug: string, company: string, day: string) => ({
  xlsx: xlsxFilename(slug, company, day),
  csv: exportFilename(slug, company, day, "csv"),
});

export const vatFigures = async (chart: Row[], totals: Row, losses: Row[]) => {
  const { supabase } = ledger({ fiscalPeriods: [], chart, entries: [] });
  const dynamic = await fetchDynamicVatAccounts(supabase, CO);
  return {
    dynamic,
    rutor: rutorFromTotals(new Map(Object.entries(totals)) as never, dynamic),
    losses: customerLossVatAdjustment(losses as never),
  };
};

export async function periodDates(
  periods: Row[],
  type: "monthly" | "quarterly" | "yearly",
  year: number,
  period: number,
  fiscalPeriodId?: string,
) {
  const { supabase } = ledger({
    fiscalPeriods: periods,
    chart: [],
    entries: [],
  });
  return resolvePeriodDates(supabase, CO, type, year, period, fiscalPeriodId);
}

/** The file as Latin-1 text, or why it is refused. */
export function psCsv(report: Row, filer: Row) {
  try {
    const { filename, content } = buildPeriodiskSammanstallningCsv(
      report as never,
      filer as never,
    ) as unknown as Row;
    return {
      filename,
      content: Buffer.from(content as Uint8Array).toString("latin1"),
    };
  } catch (error) {
    return {
      refused: (error as Row).reason,
      message: (error as Error).message,
    };
  }
}

export const cp437 = (text: string) => [...encodeSIEToCP437(text)];

/** k2BrSectionForAccount over 1000-2999 as runs of [first, last, section]. */
export function k2BrSections() {
  if (!K2_BR_LAYOUT) throw new Error("no layout");
  const runs = (form: "aktiebolag" | "ekonomisk_forening") => {
    const out: [string, string, string | null][] = [];
    for (let account = 1000; account < 3000; account++) {
      const section = (k2BrSectionForAccount(String(account), form) ?? null) as
        | string
        | null;
      const last = out.at(-1);
      if (last && last[2] === section) last[1] = String(account);
      else out.push([String(account), String(account), section]);
    }
    return out;
  };
  return {
    aktiebolag: runs("aktiebolag"),
    ekonomisk_forening: runs("ekonomisk_forening"),
  };
}
