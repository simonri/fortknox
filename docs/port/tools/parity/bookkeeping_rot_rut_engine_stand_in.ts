/**
 * The engine and settlement-account that bookkeeping_rot_rut_entries_oracle.ts hands lib/bookkeeping/rot-rut-entries.ts: findFiscalPeriod
 * answers the oracle's current `fiscalPeriodId` and records the date it was asked for; createJournalEntry returns the
 * CreateJournalEntryInput it was given; resolvePrimaryBankAccount answers 1930, a company with no cash accounts.
 */

type OracleState = { fiscalPeriodId: string | null; periodDate: string | null };

function state(): OracleState {
  return (globalThis as unknown as { __rotRutOracle: OracleState })
    .__rotRutOracle;
}

export async function findFiscalPeriod(
  _supabase: unknown,
  _companyId: string,
  date: string,
): Promise<string | null> {
  state().periodDate = date;
  return state().fiscalPeriodId;
}

export async function createJournalEntry(
  _supabase: unknown,
  _companyId: string,
  _userId: string,
  input: unknown,
): Promise<unknown> {
  return input;
}

export async function resolvePrimaryBankAccount(): Promise<string> {
  return "1930";
}
