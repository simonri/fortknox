/**
 * What the dispositions proposal reads through services whose own ports are elsewhere, answered from the case
 * closing_dispositions_oracle.ts has set: the trial balance, the entry lines of a small ledger, the tax adjustments, the
 * building plan, överavskrivningar, uppskjuten skatt, the development fund and the previous year's underskott.
 */

/* eslint-disable @typescript-eslint/no-explicit-any */
const books = () => (globalThis as Record<string, any>).__closingDispositions;
const answered = (name: string) => async () => structuredClone(books()[name]);

export const generateTrialBalance = async () => ({
  rows: structuredClone(books().trial_balance),
});
export const generateIncomeStatement = answered("income_statement");
export const loadTaxAdjustmentSnapshot = answered("adjustments");
export const loadBuildingTaxAdjustment = answered("building_tax");
export const calculateOveravskrivningar = answered("excess");
export const buildDeferredTaxProposal = answered("deferred");
export const buildDevelopmentFundProposal = answered("fund");
export const priorYearDeficit = answered("prior_year_deficit");
export const generateINK2Declaration = async () => {
  throw new Error("read through priorYearDeficit only");
};

export const priorYearDeficitWarning = (hint: any) =>
  `hint ${hint.fiscalPeriodName} ${hint.deficit}`;

export function closingDeficitOf(tax: any): number {
  const taxable = tax?.computation?.taxableResult;
  return typeof taxable === "number" && taxable < 0
    ? Math.round(-taxable * 100) / 100
    : 0;
}

/** The PostgREST filters the readers use, as a predicate over a row that has the column. */
function filter() {
  const tests: Array<(row: any) => boolean> = [];
  const on = (column: string, test: (value: any) => boolean) => {
    tests.push((row) => column === "company_id" || test(row[column]));
    return chain;
  };
  const chain: any = {
    eq: (column: string, value: any) => on(column, (v) => v === value),
    in: (column: string, values: any[]) =>
      on(column, (v) => values.includes(v)),
    gte: (column: string, value: any) => on(column, (v) => v >= value),
    lte: (column: string, value: any) => on(column, (v) => v <= value),
    keeps: (row: any) => tests.every((test) => test(row)),
  };
  return chain;
}

export async function fetchEntryLines(options: any) {
  const entries = options.filterEntries(filter());
  const lines = options.filterLines(filter());
  return books()
    .ledger.filter((row: any) => entries.keeps(row) && lines.keeps(row))
    .map((row: any) => ({
      ...row,
      journal_entries: { id: row.journal_entry_id, entry_date: row.entry_date },
    }));
}
