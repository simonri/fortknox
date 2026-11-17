/**
 * Oracle for reconciliation.api.01's accounting outputs (record_reconciliation.py).
 *
 * residualDryRun: bookResidualAndLink (src/lib/reconciliation/residual.ts) with dryRun over in-memory tables. The
 * Supabase double is revaluation_oracle.ts's filter chain, serving cash_accounts, transactions and journal_entries (a
 * journal_entries row carries its embedded `lines`, as the PostgREST select asks for them). The dry run returns
 * before any write. A refusal (ReconciliationResidualError) is recorded as {refused: {code, message}}.
 */
import { bookResidualAndLink } from "@/lib/reconciliation/residual";

type Row = Record<string, unknown>;

function filterChain(data: Row[]) {
  let filtered = [...data];
  const chain: Record<string, unknown> = {};
  chain.select = () => chain;
  chain.eq = (col: string, val: unknown) => {
    filtered = filtered.filter((row) => row[col] === val);
    return chain;
  };
  chain.in = (col: string, vals: unknown[]) => {
    filtered = filtered.filter((row) => vals.includes(row[col]));
    return chain;
  };
  chain.maybeSingle = () =>
    Promise.resolve({ data: filtered[0] ?? null, error: null });
  // biome-ignore lint/suspicious/noThenProperty: PostgREST builders are thenables; the double has to be one too
  chain.then = (resolve: (val: unknown) => void) =>
    resolve({ data: filtered, error: null });
  return chain;
}

export async function residualDryRun(
  tables: Record<string, Row[]>,
  companyId: string,
  accountKey: string,
  input: never,
): Promise<unknown> {
  const supabase = {
    from: (table: string) => filterChain(tables[table] ?? []),
  };
  try {
    return await bookResidualAndLink(
      supabase as never,
      companyId,
      "user-1",
      accountKey,
      input,
      { dryRun: true },
    );
  } catch (err) {
    const e = err as { code?: string; message: string };
    return { refused: { code: e.code ?? null, message: e.message } };
  }
}
