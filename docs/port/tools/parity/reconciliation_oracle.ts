/**
 * Oracle for reconciliation.api.01's accounting outputs (record_reconciliation.py).
 *
 * residualDryRun: bookResidualAndLink (src/lib/reconciliation/residual.ts) with dryRun over in-memory tables. The
 * Supabase double is revaluation_oracle.ts's filter chain, serving cash_accounts, transactions and journal_entries (a
 * journal_entries row carries its embedded `lines`, as the PostgREST select asks for them). The dry run returns
 * before any write. A refusal (ReconciliationResidualError) is recorded as {refused: {code, message}}.
 *
 * linkedVoucherPick (reconciliation.api.02): which bank row autoReconcileTransactionForLinkedVoucher
 * (src/lib/reconciliation/bank-reconciliation.ts) picks for a posted voucher with one cash line, over in-memory
 * tables. The candidate filter is inline in that function, so the double records the transaction id manualLink
 * asks for (its `.single()` read, which then answers "not found" so nothing is written): {picked: id}, or
 * {picked: null} when the function returned before manualLink (movement within the tolerance, no single candidate).
 */
import { autoReconcileTransactionForLinkedVoucher } from "@/lib/reconciliation/bank-reconciliation";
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

function pickChain(data: Row[], onSingle: (id: unknown) => void) {
  let filtered = [...data];
  let askedId: unknown;
  const chain: Record<string, unknown> = {};
  chain.select = () => chain;
  chain.limit = () => chain;
  chain.eq = (col: string, val: unknown) => {
    if (col === "id") askedId = val;
    filtered = filtered.filter((row) => row[col] === val);
    return chain;
  };
  chain.is = (col: string, val: unknown) => {
    filtered = filtered.filter((row) => (row[col] ?? null) === val);
    return chain;
  };
  chain.gte = (col: string, val: string) => {
    filtered = filtered.filter((row) => String(row[col]) >= val);
    return chain;
  };
  chain.lte = (col: string, val: string) => {
    filtered = filtered.filter((row) => String(row[col]) <= val);
    return chain;
  };
  chain.maybeSingle = () =>
    Promise.resolve({ data: filtered[0] ?? null, error: null });
  chain.single = () => {
    onSingle(askedId);
    return Promise.resolve({ data: null, error: { message: "not found" } });
  };
  // biome-ignore lint/suspicious/noThenProperty: PostgREST builders are thenables; the double has to be one too
  chain.then = (resolve: (val: unknown) => void) =>
    resolve({ data: filtered, error: null });
  return chain;
}

export async function linkedVoucherPick(
  cashLine: Row,
  cashCurrency: string,
  candidates: Array<{ id: string; amount: unknown }>,
): Promise<unknown> {
  const companyId = "company-1";
  const tables: Record<string, Row[]> = {
    journal_entries: [
      {
        id: "je-1",
        company_id: companyId,
        entry_date: "2026-03-15",
        status: "posted",
      },
    ],
    journal_entry_lines: [
      { journal_entry_id: "je-1", account_number: "1930", ...cashLine },
      {
        journal_entry_id: "je-1",
        account_number: "3001",
        debit_amount: 0,
        credit_amount: 0,
      },
    ],
    cash_accounts: [
      {
        id: null,
        company_id: companyId,
        ledger_account: "1930",
        currency: cashCurrency,
        is_primary: true,
      },
    ],
    transactions: candidates.map((c) => ({
      ...c,
      company_id: companyId,
      journal_entry_id: null,
      is_ignored: false,
      date: "2026-03-15",
      currency: cashCurrency,
    })),
  };
  let picked: unknown = null;
  const supabase = {
    from: (table: string) =>
      pickChain(tables[table] ?? [], (id) => {
        picked = id;
      }),
  };
  const result = await autoReconcileTransactionForLinkedVoucher(
    supabase as never,
    companyId,
    "user-1",
    "je-1",
  );
  return { picked, result };
}
