/**
 * Oracle for the measure registry (reports.api.11, record_reports_measures.py), over the measure tests' own in-memory company
 * (src/lib/measures/__tests__/fixtures.ts on fake-ledger.ts), on a fixed day.
 *
 * measures(name): {data, answers}. `data` is the scenario's company as rows, which the Python test writes to the database; `answers`
 * what getMeasure and explainMeasure answer for each of the scenario's questions, data_status left out: the fake ledger
 * answers no bank or draft counts.
 *
 * list(): listMeasures().
 */
import "./vitest_stand_in";
import { createFakeLedger } from "@/lib/measures/__tests__/fake-ledger";
import {
  CO,
  CUS1,
  FP,
  fixtureData,
  OB,
} from "@/lib/measures/__tests__/fixtures";
import {
  explainMeasure,
  getMeasure,
  listMeasures,
} from "@/lib/measures/registry";
import type { MeasureParams } from "@/lib/measures/types";

const TODAY = "2026-10-16";
const RealDate = Date;
class FixedDate extends RealDate {
  constructor(...args: unknown[]) {
    super(...((args.length ? args : [`${TODAY}T10:00:00.000Z`]) as [string]));
  }
  static now() {
    return RealDate.parse(`${TODAY}T10:00:00.000Z`);
  }
}

type Data = ReturnType<typeof fixtureData>;
type Question = [id: string, params: MeasureParams, page?: Page];
type Page = { limit?: number; offset?: number };

const base = fixtureData();
const E = (n: number) =>
  `e0000000-0000-4000-8000-${String(n).padStart(12, "0")}`;

const BALANCES = [
  "accounts_receivable",
  "accounts_payable",
  "bank_balance",
  "liquid_funds",
  "result_to_date",
];
const RANGED = ["net_revenue", "operating_expenses"];
const REGISTERS = ["unpaid_customer_invoices", "unpaid_supplier_invoices"];
const vat = (
  period_type: "monthly" | "quarterly" | "yearly",
  period: number,
  more = {},
): Question => ["vat_payable", { period_type, year: 2026, period, ...more }];

const QUESTIONS: Question[] = [
  ...[...BALANCES, ...REGISTERS].flatMap((id): Question[] => [
    [id, {}],
    ...["2026-01-01", "2026-03-01", "2026-06-30", "2026-12-31"].map(
      (as_of_date): Question => [id, { as_of_date }],
    ),
  ]),
  ...RANGED.flatMap((id): Question[] => [
    [id, {}],
    [id, { period_id: FP }],
    [id, { to_date: "2026-05-31" }],
    [id, { period_id: FP, from_date: "2026-04-01", to_date: "2026-06-30" }],
    [id, { from_date: "2026-07-01" }],
  ]),
  vat("quarterly", 1),
  vat("quarterly", 2),
  vat("quarterly", 3),
  vat("monthly", 2),
  vat("yearly", 1),
  vat("yearly", 1, { period_id: FP }),
  // Pages.
  ["result_to_date", { as_of_date: "2026-06-30" }, { limit: 2 }],
  ["result_to_date", { as_of_date: "2026-06-30" }, { limit: 0, offset: 3 }],
  ["result_to_date", { as_of_date: "2026-06-30" }, { limit: 9999, offset: -1 }],
  ["result_to_date", { as_of_date: "2026-06-30" }, { offset: 99 }],
  // Refusals.
  ["cash", {}],
  ['ka"ssa å', {}],
  ["vat_payable", {}],
  ["vat_payable", { period_type: "monthly", year: 2026 }],
  vat("quarterly", 5),
  vat("yearly", 2),
  vat("monthly", 0),
  vat("monthly", 1, { period_id: FP }),
  vat("yearly", 1, { period_id: OB }),
  vat("yearly", 1, { from_date: "2026-01-01", to_date: "2026-02-01" }),
  ["accounts_receivable", { from_date: "2026-01-01", period: 2 }],
  ["net_revenue", { as_of_date: "2026-01-01" }],
  ["accounts_receivable", { as_of_date: "2024-06-30" }],
  ["result_to_date", { as_of_date: "2024-06-30" }],
  ["net_revenue", { from_date: "2024-06-30" }],
  ["net_revenue", { period_id: OB }],
  ["net_revenue", { period_id: FP, from_date: "2025-12-01" }],
  ["net_revenue", { period_id: FP, from_date: "" }],
  [
    "net_revenue",
    { period_id: FP, from_date: "2026-06-01", to_date: "2026-05-01" },
  ],
  ["unpaid_customer_invoices", { as_of_date: "2026-02-30" }],
  ["bank_balance", { as_of_date: "20260201" }],
  ["bank_balance", { as_of_date: "2031-01-01" }],
];

const account = (
  account_number: string,
  account_name: string,
  account_class: number,
) => ({
  account_number,
  account_name,
  account_class,
});
const openInvoice = (n: number, more: Record<string, unknown>) => ({
  ...base.invoices![0],
  id: `a1000000-0000-4000-8000-${String(n).padStart(12, "0")}`,
  invoice_number: String(1000 + n),
  ...more,
});
const supplierInvoice = (n: number, more: Record<string, unknown>) => ({
  ...base.supplierInvoices![0],
  id: `b2000000-0000-4000-8000-${String(n).padStart(12, "0")}`,
  ...more,
});

const SCENARIOS: Record<string, { data: Data; questions?: Question[] }> = {
  base: { data: base },
  chosen_cash_accounts: {
    data: fixtureData({ kpiOverrides: { cashPosition: ["1930", "1686"] } }),
    questions: [["liquid_funds", {}]],
  },
  no_chosen_cash_accounts: {
    data: fixtureData({
      kpiOverrides: { cashPosition: [], vatLiability: ["2611"] },
    }),
    questions: [["liquid_funds", {}]],
  },
  empty_bank_register: {
    data: fixtureData({ cashAccounts: base.cashAccounts!.slice(2) }),
    questions: [["bank_balance", {}]],
  },
  // The bank role's account is not in the register, a registered one is not in the chart or the books.
  other_bank_accounts: {
    data: fixtureData({
      cashAccounts: [
        base.cashAccounts![1],
        { ...base.cashAccounts![0], ledger_account: "1920" },
      ],
    }),
    questions: [["bank_balance", {}]],
  },
  broken_fiscal_year: {
    data: fixtureData({
      fiscalPeriods: [
        {
          ...base.fiscalPeriods[0],
          name: "Räkenskapsår 2026/2027",
          period_end: "2027-06-30",
        },
      ],
    }),
    questions: [
      vat("yearly", 1),
      vat("quarterly", 1),
      ["net_revenue", {}],
      ["vat_payable", { period_type: "yearly", year: 2027, period: 1 }],
      ["vat_payable", { period_type: "quarterly", year: 2025, period: 4 }],
    ],
  },
  no_fiscal_year: {
    data: fixtureData({ fiscalPeriods: [], entries: [] }),
    questions: [vat("yearly", 1), ["net_revenue", {}], ["bank_balance", {}]],
  },
  accounts_without_ruta: {
    data: fixtureData({
      chart: [
        ...base.chart,
        account("3090", "Försäljning projekt", 3),
        account("2619", "Egen moms", 2),
      ],
      entries: [
        ...base.entries,
        {
          id: E(20),
          entry_date: "2026-05-05",
          voucher_number: 20,
          description: "Tjänst",
          source_type: "manual",
          fiscal_period_id: FP,
          lines: [
            { account_number: "1930", debit: 1250.35 },
            { account_number: "3090", credit: 1000.28 },
            { account_number: "2619", credit: 250.07 },
          ],
        },
      ],
    }),
    questions: [vat("quarterly", 2), ["net_revenue", {}], ["bank_balance", {}]],
  },
  // An opening balance on resultatkonton is in the report's rows and in no line of the huvudbok.
  opening_on_result_accounts: {
    data: fixtureData({
      entries: base.entries.map((e) =>
        e.id === OB
          ? {
              ...e,
              lines: [
                ...e.lines,
                { account_number: "3001", credit: 700.5 },
                { account_number: "5010", debit: 700.5 },
              ],
            }
          : e,
      ),
    }),
    questions: [
      ["net_revenue", {}],
      ["operating_expenses", {}],
      ["result_to_date", {}],
      ["net_revenue", { from_date: "2026-04-01" }],
    ],
  },
  // Verifikat of one day in several series, one without a series order of its own.
  several_series: {
    data: fixtureData({
      entries: [
        ...base.entries,
        ...["b", "B", "C", "K"].map((voucher_series, i) => ({
          id: E(30 + i),
          entry_date: "2026-05-02",
          voucher_series,
          voucher_number: 7,
          description: "",
          source_type: "manual",
          fiscal_period_id: FP,
          lines: [
            { account_number: "1930", debit: 0.1 },
            { account_number: "3001", credit: 0.1 },
          ],
        })),
      ],
    }),
    questions: [
      ["bank_balance", {}],
      ["result_to_date", {}],
      vat("quarterly", 2),
    ],
  },
  foreign_and_credited: {
    data: fixtureData({
      invoices: [
        ...base.invoices!,
        openInvoice(3, {
          total: 100,
          currency: "EUR",
          exchange_rate: null,
          due_date: "2026-09-01",
        }),
        openInvoice(4, {
          total: 99.99,
          currency: "EUR",
          exchange_rate: 11.4567,
          due_date: "2026-11-30",
        }),
        openInvoice(5, {
          customer_id: CUS1.replace(/1$/, "3"),
          customer: { id: CUS1.replace(/1$/, "3"), name: "Åkeri AB" },
          total: 50,
          currency: "USD",
          exchange_rate: null,
        }),
      ],
      supplierInvoices: [
        ...base.supplierInvoices!,
        supplierInvoice(3, {
          supplier_invoice_number: null,
          arrival_number: 9,
          total: 33.33,
          remaining_amount: 33.33,
          currency: "EUR",
          exchange_rate: 11.1111,
        }),
        supplierInvoice(4, {
          arrival_number: 10,
          supplier_invoice_number: "F-9",
          total: 10,
          remaining_amount: 10,
          currency: "EUR",
          exchange_rate: null,
        }),
      ],
    }),
    questions: REGISTERS.map((id): Question => [id, {}]),
  },
  // Receivables booked before the register's first invoice.
  incomplete_register: {
    data: fixtureData({
      entries: base.entries.map((e) =>
        e.id === E(1)
          ? { ...e, source_type: "manual", entry_date: "2026-02-09" }
          : e,
      ),
    }),
    questions: [
      ["unpaid_customer_invoices", {}],
      ["accounts_receivable", {}],
    ],
  },
  nothing_open: {
    data: fixtureData({ invoices: [], supplierInvoices: [] }),
    questions: REGISTERS.map((id): Question => [id, {}]),
  },
};

export const scenarioNames = () => Object.keys(SCENARIOS);

/** The answer as the doors write it, without the trust signals. */
const answered = (outcome: unknown) => {
  const plain = JSON.parse(JSON.stringify(outcome));
  if (plain.ok) delete plain.data.data_status;
  return plain;
};

export async function measures(name: string) {
  const { data: rows, questions = QUESTIONS } = SCENARIOS[name];
  // The database answers the momskod columns the fixtures leave out as null.
  const unset = {
    default_vat_rate: null,
    default_vat_treatment: null,
    vat_box: null,
  };
  const data = { ...rows, chart: rows.chart.map((a) => ({ ...unset, ...a })) };
  const ctx = { supabase: createFakeLedger(data).supabase, companyId: CO };
  const answers = [];
  globalThis.Date = FixedDate as DateConstructor;
  try {
    for (const [measure, params, page] of questions) {
      const value = answered(await getMeasure(ctx, measure, params));
      const explanation = answered(
        await explainMeasure(ctx, measure, params, page),
      );
      answers.push({ measure, params, page: page ?? {}, value, explanation });
    }
  } finally {
    globalThis.Date = RealDate;
  }
  return { data: JSON.parse(JSON.stringify(data)), answers };
}

export const list = () => listMeasures();
