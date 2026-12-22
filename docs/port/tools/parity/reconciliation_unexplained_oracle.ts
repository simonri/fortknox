/**
 * Oracle for the unexplained checks and their registry (record_reconciliation_unexplained.py): the six checks of
 * src/lib/unexplained/checks, run and explained over the unexplained tests' in-memory company
 * (src/lib/unexplained/__tests__/fixtures.ts over lib/measures/__tests__/fake-ledger.ts).
 *
 * checkScenario(name): {data, reports, checks, registry}. `data` is the company as rows, which the Python test writes to the
 * database; `reports` what the reports the checks read answered (reports' chunks port them; the Python test hands
 * these answers in): the two reconciliation cards, the two reskontra ledgers, the control accounts' huvudbok, the
 * trial balance at each bank day, the filed momsdeklarationer, each filed period's momsredovisning proposal and the
 * momsredovisningar dated after it; `checks` each check's results without their source, each with its breakdown;
 * `registry` what registry.ts answers: the queue, the briefing, each check, and each result's explanation, whole and as
 * a page of one.
 *
 * definitions(): the checks' definitions without their functions.
 */
import "./vitest_stand_in";
import { addDaysIso } from "@/lib/dates/iso";
import { createFakeLedger } from "@/lib/measures/__tests__/fake-ledger";
import { generateARLedger } from "@/lib/reports/ar-ledger";
import { generateARReconciliation } from "@/lib/reports/ar-reconciliation";
import { generateGeneralLedger } from "@/lib/reports/general-ledger";
import { generateSupplierLedger } from "@/lib/reports/supplier-ledger";
import { generateReconciliation as generateSupplierReconciliation } from "@/lib/reports/supplier-reconciliation";
import { generateTrialBalance } from "@/lib/reports/trial-balance";
import { buildVatSettlementProposal } from "@/lib/reports/vat-settlement";
import {
  lateSettlementLookupEnd,
  settlementsDated,
} from "@/lib/reports/vat-settlement-match";
import {
  type CheckFixtureOptions,
  CO,
  checkFixture,
  FP,
  MANUAL_AR,
  MANUAL_PAYABLE,
  MANUAL_RECEIVABLE,
  SKV_ROW2,
  skvRow,
  TODAY,
  unbookedRow,
  withCarriedForwardIb,
} from "@/lib/unexplained/__tests__/fixtures";
import { bankBalanceVsBank } from "@/lib/unexplained/checks/bank-balance";
import {
  payablesVsLedger,
  receivablesVsLedger,
} from "@/lib/unexplained/checks/reskontra";
import { skattekontoVsSkatteverket } from "@/lib/unexplained/checks/skattekonto";
import { unbookedBankLinesOverdue } from "@/lib/unexplained/checks/unbooked-bank";
import { vatDeclaredNotSettled } from "@/lib/unexplained/checks/vat-settlement";
import {
  explainUnexplained,
  getUnexplainedCheck,
  listUnexplained,
  summarizeUnexplained,
} from "@/lib/unexplained/registry";
import type { AnyCheckDefinition, CheckContext } from "@/lib/unexplained/types";
import { listVatFilings } from "@/lib/vat/filing-record-store";

const CHECKS: AnyCheckDefinition[] = [
  receivablesVsLedger,
  payablesVsLedger,
  bankBalanceVsBank,
  skattekontoVsSkatteverket,
  vatDeclaredNotSettled,
  unbookedBankLinesOverdue,
];

const E = (n: number) =>
  `e0000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
const AT = "2026-06-30T10:00:00.000Z";
const SKV_AT = "2026-06-30T08:00:00.000Z";

const line = (account_number: string, debit: number, credit: number) => ({
  account_number,
  debit,
  credit,
});

const entry = (
  id: string,
  date: string,
  number: number,
  description: string,
  source: string,
  lines: ReturnType<typeof line>[],
  extra = {},
) => ({
  id,
  entry_date: date,
  voucher_number: number,
  description,
  source_type: source,
  fiscal_period_id: FP,
  lines,
  ...extra,
});

type Data = ReturnType<typeof checkFixture>;
type Scenario = CheckFixtureOptions & { patch?: (data: Data) => Data };

const base = checkFixture();

const LATE = E(801);
/** Q2 2026 holds 2611 1 250 (credit) and 2641 100 (debit): ruta 49 is 1 150. */
const q2Settlement = (
  date = "2026-08-12",
  lines = [line("2611", 1250, 0), line("2641", 0, 100), line("2650", 0, 1150)],
  extra = {},
) => entry(LATE, date, 60, "Momsomföring Q2", "manual", lines, extra);
const THREE_QUARTERS = ["2026-Q1", "2026-Q2", "2026-Q3"];
const FP_2027 = "f0000000-0000-4000-8000-000000002027";
const interest = skvRow({
  id: SKV_ROW2,
  transaktionsdatum: "2026-06-01",
  transaktionstext: "Kostnadsränta",
  belopp_skatteverket: -12,
  journal_entry_id: null,
});

const SCENARIOS: Record<string, Scenario> = {
  base: {},
  every_open_invoice_booked: {
    invoices: base.invoices!.filter((i) => i.invoice_number === "1001"),
  },
  manual_receivable: { extraEntries: [MANUAL_RECEIVABLE] },
  invoice_storno_and_correction: {
    extraEntries: [
      entry(
        E(501),
        "2026-02-11",
        50,
        "Storno Faktura 1001",
        "storno",
        [line("1510", 0, 12500), line("3001", 10000, 0), line("2611", 2500, 0)],
        { reverses_id: E(1) },
      ),
      entry(
        E(502),
        "2026-02-11",
        51,
        "Rättelse Faktura 1001",
        "correction",
        [line("1510", 12500, 0), line("3001", 0, 10000), line("2611", 0, 2500)],
        { correction_of_id: E(1) },
      ),
    ],
  },
  manual_receivable_and_its_storno: {
    extraEntries: [
      { ...MANUAL_RECEIVABLE, status: "reversed" },
      entry(
        E(503),
        "2026-07-03",
        52,
        "Storno Manuell kundfordran",
        "storno",
        [line("1510", 0, 700), line("3001", 700, 0)],
        { reverses_id: MANUAL_AR },
      ),
    ],
  },
  /** E(3) is an invoice_paid verifikat no payment names; invoice 1001 is booked by the manual verifikat. */
  corrections_judged_by_source_or_by_reference: {
    invoices: base.invoices!.map((i) =>
      i.invoice_number === "1001" ? { ...i, journal_entry_id: MANUAL_AR } : i,
    ),
    extraEntries: [
      MANUAL_RECEIVABLE,
      entry(
        E(504),
        "2026-07-04",
        53,
        "Rättelse av betalning",
        "correction",
        [line("1510", 10, 0), line("3911", 0, 10)],
        { correction_of_id: E(3) },
      ),
      entry(
        E(505),
        "2026-07-05",
        54,
        "Rättelse av manuell faktura",
        "correction",
        [line("1510", 20, 0), line("3911", 0, 20)],
        { correction_of_id: MANUAL_AR },
      ),
    ],
  },
  manual_payable: { extraEntries: [MANUAL_PAYABLE] },
  supplier_invoice_not_booked: {
    supplierInvoices: base.supplierInvoices!.map((i) => ({
      ...i,
      registration_journal_entry_id: null,
    })),
  },
  /** Two manual verifikat a day, and a booked invoice paid in the register alone: labels sort, a residual stays. */
  residual_and_order: {
    invoices: base.invoices!.map((i) =>
      i.invoice_number === "1002"
        ? { ...i, paid_amount: 0 }
        : { ...i, journal_entry_id: E(1), paid_amount: 1000 },
    ),
    extraEntries: [
      entry(E(601), "2026-10-01", 61, "Ändring kund", "manual", [
        line("1510", 100.5, 0),
        line("3911", 0, 100.5),
      ]),
      entry(E(602), "2026-10-01", 60, "zeta", "manual", [
        line("1510", 0, 40.25),
        line("3911", 40.25, 0),
      ]),
      entry(E(603), "2026-10-01", 62, "", "manual", [
        line("2440", 0, 33.33),
        line("6110", 33.33, 0),
      ]),
    ],
  },
  carried_forward_ib: { patch: withCarriedForwardIb },
  cash_method: { accountingMethod: "cash" },
  foreign_invoice_without_rate: {
    invoices: [
      ...base.invoices!,
      {
        ...base.invoices![1],
        id: "a1000000-0000-4000-8000-000000000009",
        invoice_number: "1009",
        currency: "EUR",
        exchange_rate: null,
      },
    ],
  },
  unbooked_bank_row: {
    bankBalance: { amount: 56350, at: AT },
    transactions: [unbookedRow()],
  },
  /** A row dated after the bank's day is not in its balance. */
  unbooked_bank_row_after_the_day: {
    bankBalance: { amount: 56350, at: AT },
    transactions: [unbookedRow({ date: "2026-07-01" })],
  },
  bank_residual: {
    bankBalance: { amount: 55000.5, at: AT },
    transactions: [unbookedRow({ amount: -99.5, description: null })],
  },
  bank_day: {
    bankBalance: {
      amount: 55500,
      at: AT,
      reference: {
        date: "2026-06-29",
        type: "closingBooked",
        fetched_at: "2026-06-30T10:00:00+00:00",
      },
    },
  },
  fetch_day: { bankBalance: { amount: 55500, at: AT } },
  bank_in_eur: {
    patch: (d) => ({
      ...d,
      cashAccounts: d.cashAccounts!.map((a) =>
        a.ledger_account === "1930" ? { ...a, currency: "EUR" } : a,
      ),
    }),
  },
  shared_ledger_account: {
    patch: (d) => ({
      ...d,
      cashAccounts: d.cashAccounts!.map((a) =>
        a.ledger_account === "1940" ? { ...a, ledger_account: "1930" } : a,
      ),
    }),
  },
  no_bank_account: { patch: (d) => ({ ...d, cashAccounts: [] }) },
  bank_day_outside_the_books: {
    bankBalance: { amount: 100, at: "2027-02-01T10:00:00.000Z" },
  },
  skattekonto_ok: { skvSaldo: { amount: 5000, at: SKV_AT } },
  skattekonto_event_missing: {
    skvSaldo: { amount: 4988, at: SKV_AT },
    skvRows: [skvRow(), interest],
  },
  skattekonto_both_sides: {
    skvSaldo: { amount: 4900, at: "2026-10-15T08:00:00.000Z" },
    skvRows: [
      skvRow(),
      interest,
      skvRow({
        id: "5c000000-0000-4000-8000-000000000003",
        transaktionsdatum: "2026-06-02",
        transaktionstext: "Korrigering",
        belopp_skatteverket: -88,
        journal_entry_id: null,
        is_ignored: true,
      }),
    ],
    extraEntries: [
      entry(E(701), "2026-06-01", 70, "Skatt på eget initiativ", "manual", [
        line("1630", 0, 250),
        line("2510", 250, 0),
      ]),
    ],
  },
  skattekonto_never_fetched: { skvRows: [skvRow()] },
  skattekonto_disconnected: {
    skvSaldo: { amount: 0, at: "2026-06-30T04:00:00.000Z" },
    skvRows: [skvRow()],
    skvDisconnected: true,
  },
  vat_not_registered: { vatRegistered: false },
  vat_nothing_declared: { declared: [] },
  /** Eight declared periods, the newest six read; the 2024 and 2025 ones have nothing to clear. */
  vat_many_declared: {
    declared: [
      "2024-Q3",
      "2024-Q4",
      "2025-Q1",
      "2025-Q2",
      "2025-Q3",
      "2025-Q4",
      "2026-Q1",
      "2026-Q2",
    ],
  },
  vat_settled_after_the_period: {
    extraEntries: [q2Settlement()],
    vatShapedEntryIds: [LATE],
  },
  vat_settled_against_the_skattekonto: {
    extraEntries: [
      q2Settlement("2026-10-15", [
        line("2611", 1250, 0),
        line("2641", 0, 100),
        line("1630", 0, 1150),
      ]),
    ],
    vatShapedEntryIds: [LATE],
  },
  vat_settled_inside_a_later_declared_period: {
    declared: THREE_QUARTERS,
    extraEntries: [q2Settlement()],
    vatShapedEntryIds: [LATE],
  },
  vat_later_period_settles_itself: {
    declared: THREE_QUARTERS,
    extraEntries: [
      entry(E(802), "2026-07-15", 61, "Försäljning juli", "manual", [
        line("1930", 1150, 0),
        line("2641", 100, 0),
        line("2611", 0, 1250),
      ]),
      q2Settlement(),
    ],
    vatShapedEntryIds: [LATE],
  },
  vat_possible_late_settlements: {
    extraEntries: [
      q2Settlement("2026-08-12", [
        line("2611", 2500, 0),
        line("2650", 0, 2500),
      ]),
      entry(E(803), "2026-09-12", 62, "Moms", "manual", [
        line("2611", 0.5, 0),
        line("2650", 0, 0.5),
      ]),
    ],
    vatShapedEntryIds: [LATE, E(803)],
  },
  vat_settled_after_the_window: {
    extraEntries: [
      q2Settlement("2027-08-05", undefined, { fiscal_period_id: FP_2027 }),
    ],
    vatShapedEntryIds: [LATE],
    patch: (d) => ({
      ...d,
      fiscalPeriods: [
        ...d.fiscalPeriods,
        {
          ...d.fiscalPeriods[0],
          id: FP_2027,
          name: "Räkenskapsår 2027",
          period_start: "2027-01-01",
          period_end: "2027-12-31",
          opening_balance_entry_id: null,
        },
      ],
    }),
  },
  vat_draft_settlement: {
    extraEntries: [
      {
        ...q2Settlement("2026-06-30"),
        description: "Momsredovisning Kvartal 2 2026",
        source_type: "vat_settlement",
        status: "draft",
      },
    ],
  },
  /** More input than output VAT, with öre the whole-krona filing drops. */
  vat_refund_with_ore: {
    extraEntries: [
      entry(E(804), "2026-06-15", 63, "Maskin", "manual", [
        line("5410", 8003, 0),
        line("2641", 2000.75, 0),
        line("1930", 0, 10003.75),
      ]),
    ],
  },
  /** Two overdue, one of them triaged; an ignored, a private and a recent row are not counted. */
  overdue_bank_rows: {
    transactions: [
      unbookedRow(),
      unbookedRow({
        id: "d0000000-0000-4000-8000-000000000002",
        date: "2026-02-10",
        description: null,
        amount: -49.5,
        is_business: true,
      }),
      unbookedRow({
        id: "d0000000-0000-4000-8000-000000000003",
        is_ignored: true,
      }),
      unbookedRow({
        id: "d0000000-0000-4000-8000-000000000004",
        is_business: false,
      }),
      unbookedRow({
        id: "d0000000-0000-4000-8000-000000000005",
        date: "2026-09-01",
      }),
    ],
  },
  one_recent_bank_row: { transactions: [unbookedRow({ date: "2026-09-01" })] },
};

/** A reskontra ledger without its aging, which counts from the day of the recording. */
function unaged(ledger: { entries: Array<{ invoices?: object[] }> }) {
  return {
    entries: ledger.entries.map((e) => {
      const { customer_name, supplier_name } = e as Record<string, unknown>;
      const invoices = (e.invoices ?? []).map((i) => ({
        ...i,
        days_overdue: 0,
      }));
      return customer_name === undefined
        ? { supplier_name, invoices }
        : { customer_name, invoices };
    }),
  };
}

export function scenarioNames(): string[] {
  return Object.keys(SCENARIOS);
}

async function vatReports(supabase: CheckContext["supabase"]) {
  const filings = await listVatFilings(supabase, CO);
  const proposals: Record<string, unknown> = {};
  const settlements: Record<string, unknown> = {};
  for (const { period_type, year, period } of filings) {
    const proposal = await buildVatSettlementProposal(
      supabase,
      CO,
      period_type,
      year,
      period,
    );
    proposals[`${period_type}:${year}:${period}`] = proposal;
    const from = addDaysIso(proposal.period.end, 1);
    const to = lateSettlementLookupEnd(
      proposal.period.end,
      proposal.entry_date,
    );
    settlements[`${from}..${to}`] = await settlementsDated(
      supabase,
      CO,
      from,
      to,
    );
  }
  return {
    vat_filings: filings,
    vat_proposals: proposals,
    settlements_dated: settlements,
  };
}

async function registryAnswers(supabase: CheckContext["supabase"]) {
  const company = { supabase, companyId: CO };
  const today = { today: TODAY };
  const list = await listUnexplained(company, today);
  const checks: Record<string, unknown> = {};
  const explanations = [];
  for (const { id } of CHECKS) {
    const outcome = await getUnexplainedCheck(company, id, today);
    if (!outcome.ok) throw new Error(outcome.code);
    checks[id] = outcome.data;
    for (const { explain } of outcome.data.results) {
      const { check_id, ...params } = explain.arguments;
      for (const page of [{ limit: 200 }, { limit: 1 }]) {
        explanations.push({
          check_id,
          params,
          limit: page.limit,
          outcome: await explainUnexplained(company, id, params, page, today),
        });
      }
    }
  }
  return {
    list,
    briefing: await summarizeUnexplained(company, today),
    checks,
    explanations,
  };
}

export async function checkScenario(name: string) {
  const { patch, ...options } = SCENARIOS[name];
  const built = checkFixture(options);
  // public.open_bank_rows over the fixture's rows, as checks.test.ts answers it.
  const open = (options.transactions ?? []).filter(
    (t) => !t.is_ignored && t.is_business !== false && !t.is_booked,
  );
  const data = (patch ?? ((d: Data) => d))({
    ...built,
    extraTables: { ...built.extraTables, open_bank_rows: open },
  });
  const { supabase } = createFakeLedger(data);
  const ctx: CheckContext = { supabase, companyId: CO, today: TODAY };

  const checks: Record<string, unknown> = {};
  const bankDays = new Set<string>();
  for (const check of CHECKS) {
    const results = [];
    for (const run of await check.run(ctx)) {
      const breakdown = await check.explain(ctx, run);
      const { source, ...result } = run;
      if (check === bankBalanceVsBank && source) bankDays.add(run.as_of);
      results.push({ result, breakdown });
    }
    checks[check.id] = results;
  }

  const trialBalances: Record<string, unknown> = {};
  for (const day of bankDays) {
    trialBalances[day] = await generateTrialBalance(supabase, CO, FP, {
      closingEntry: "include",
      toDate: day,
    });
  }
  return {
    data,
    reports: {
      ar_reconciliation: await generateARReconciliation(supabase, CO, FP),
      supplier_reconciliation: await generateSupplierReconciliation(
        supabase,
        CO,
        FP,
      ),
      ar_ledger: unaged(
        await generateARLedger(supabase, CO, undefined, { strict: true }),
      ),
      supplier_ledger: unaged(
        await generateSupplierLedger(supabase, CO, undefined, {
          strict: true,
          includeInvoices: true,
        }),
      ),
      general_ledger_1510_1513: await generateGeneralLedger(
        supabase,
        CO,
        FP,
        "1510",
        "1513",
      ),
      general_ledger_2440_2440: await generateGeneralLedger(
        supabase,
        CO,
        FP,
        "2440",
        "2440",
      ),
      trial_balances: trialBalances,
      ...(await vatReports(supabase)),
    },
    checks,
    registry: await registryAnswers(supabase),
  };
}

export function definitions() {
  return CHECKS.map(
    ({ run: _run, explain: _explain, ...definition }) => definition,
  );
}
