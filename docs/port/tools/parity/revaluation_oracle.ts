/**
 * previewCurrencyRevaluation (src/lib/bookkeeping/currency-revaluation.ts) over in-memory tables, for the ledger.api.07
 * parity fixture (record_ledger_revaluation.py). The Supabase double is currency-revaluation.test.ts's filter chain
 * plus `limit`, serving invoices, supplier_invoices, company_settings, the two payment tables and exchange_rates. A
 * case's closing rates are exchange_rates rows for the closing date, so fetchExchangeRate answers from its cache read;
 * `fetch` throws, so a currency without a row takes the degraded path (no network, latest cached read, null).
 */
import { previewCurrencyRevaluation } from "@/lib/bookkeeping/currency-revaluation";

type Row = Record<string, unknown>;

function filterChain(data: Row[]) {
  let filtered = [...data];
  const chain: Record<string, unknown> = {};
  const self = () => chain;
  chain.select = self;
  chain.eq = (col: string, val: unknown) => {
    filtered = filtered.filter((row) => row[col] === val);
    return chain;
  };
  chain.neq = (col: string, val: unknown) => {
    filtered = filtered.filter((row) => row[col] !== val);
    return chain;
  };
  chain.in = (col: string, vals: unknown[]) => {
    filtered = filtered.filter((row) => vals.includes(row[col]));
    return chain;
  };
  chain.lte = (col: string, val: string) => {
    filtered = filtered.filter(
      (row) => row[col] != null && String(row[col]) <= val,
    );
    return chain;
  };
  // Rows arrive in id order already (the generator sorts them), which is what .order('id') asks of PostgREST.
  chain.order = self;
  chain.limit = (n: number) => {
    filtered = filtered.slice(0, n);
    return chain;
  };
  chain.maybeSingle = () =>
    Promise.resolve({ data: filtered[0] ?? null, error: null });
  chain.range = (from: number, to: number) => ({
    // biome-ignore lint/suspicious/noThenProperty: PostgREST builders are thenables; the double has to be one too
    then: (resolve: (val: unknown) => void) =>
      resolve({ data: filtered.slice(from, to + 1), error: null }),
  });
  // biome-ignore lint/suspicious/noThenProperty: PostgREST builders are thenables; the double has to be one too
  chain.then = (resolve: (val: unknown) => void) =>
    resolve({ data: filtered, error: null });
  return chain;
}

export async function previewFromTables(
  tables: Record<string, Row[]>,
  companyId: string,
  closingDate: string,
) {
  globalThis.fetch = (() =>
    Promise.reject(
      new Error("no network in the parity oracle"),
    )) as typeof fetch;
  const supabase = {
    from: (table: string) => filterChain(tables[table] ?? []),
  };
  return previewCurrencyRevaluation(supabase as any, companyId, closingDate);
}
