/**
 * What reports_bokslutsbilagor_oracle.ts hands lib/reports/bokslutsbilagor in place of the reconciliation, the sign-offs and the
 * bokslut checklist: the answers of the case the oracle put in globalThis, where a null answer is a read that failed.
 */

type Row = Record<string, any>;

const answers = (): Row =>
  (globalThis as unknown as { __bilagorOracle: Row }).__bilagorOracle;

async function read(name: string) {
  const answer = answers()[name];
  if (answer === null) throw new Error(`${name} down`);
  return answer;
}

const byKey = (rows: Row[], key: string) =>
  new Map(rows.map((row) => [row[key], row]));

export const CLOSING_RECONCILIATION = {
  listAccounts: () => read("accounts"),
  balanceSheetSnapshot: async () => ({
    rows: byKey(await read("balances"), "account_number"),
  }),
  specificationAmounts: async (
    _supabase: unknown,
    _companyId: string,
    _snapshot: unknown,
    only: ReadonlySet<string>,
  ) =>
    byKey(
      answers().specifications.filter((row: Row) =>
        only.has(row.account_number),
      ),
      "account_number",
    ),
  get specificationProviders() {
    return answers().providers;
  },
  attachmentRowsInRange: () => read("attachments"),
};

export const RECONCILIATION_SIGNOFFS = {
  latest: async () => byKey(await read("latest"), "account_key"),
  fromRow: (row: Row) => row,
};

export const buildBokslutChecklist = async () => answers().checklist;
