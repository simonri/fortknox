/**
 * What tax_ink2_oracle.ts hands lib/reports/ink2 in place of the modules that read the books: the trial balances, the tax
 * adjustments, the building tax plan and the previous räkenskapsår, all out of the case the oracle put in globalThis.
 */

type Row = Record<string, any>;
type Book = {
  period: Row;
  closed: Row[];
  pre_closing: Row[];
  adjustments: Row;
  building: Row;
};
type OracleState = { books: Record<string, Book> };

function state(): OracleState {
  return (globalThis as unknown as { __ink2Oracle: OracleState }).__ink2Oracle;
}

export const MEMBERSHIP_FEE_ACCOUNT = "3901";

export async function generateTrialBalance(
  _supabase: unknown,
  _companyId: string,
  periodId: string,
  options: { closingEntry: string },
) {
  const book = state().books[periodId];
  return {
    rows:
      options.closingEntry === "exclude-final" ? book.pre_closing : book.closed,
  };
}

export async function loadTaxAdjustmentSnapshot(
  _supabase: unknown,
  _companyId: string,
  periodId: string,
) {
  return state().books[periodId].adjustments;
}

export async function loadBuildingTaxAdjustment(
  _supabase: unknown,
  _companyId: string,
  period: Row,
) {
  return state().books[period.id].building;
}

export async function resolvePreviousFiscalPeriod(
  _supabase: unknown,
  _companyId: string,
  current: Row,
) {
  const previous = current.previous_period_id;
  return previous ? state().books[previous].period : null;
}
