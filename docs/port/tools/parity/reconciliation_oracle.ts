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
 *
 * reconciliationStatus, linkSplitDryRun, glAccountBalance and glOpeningBalanceFloor (reconciliation.api.02):
 * getReconciliationStatus' figures, linkTransactionToVouchers' resolved split (dryRun), and gl-balance.ts'
 * sumAccountBalance / findOpeningBalanceFloor, each over in-memory tables served by memSupabase.
 *
 * skattekontoLedger (reconciliation.api.03): getSkattekontoReconciliationStatus
 * (src/lib/reconciliation/skattekonto-reconciliation.ts) over in-memory tables, recording the per-entry 1630 nets it
 * lists as unmatched_ledger (sorted by id), the history start and ledger_balance_before_start (the balance before the
 * start minus the rows linked to verifikat with a 1630 line dated before it).
 */
import {
  autoReconcileTransactionForLinkedVoucher,
  getReconciliationStatus,
  linkTransactionToVouchers,
} from "@/lib/reconciliation/bank-reconciliation";
import {
  findOpeningBalanceFloor,
  sumAccountBalance,
} from "@/lib/reconciliation/gl-balance";
import { bookResidualAndLink } from "@/lib/reconciliation/residual";
import { getSkattekontoReconciliationStatus } from "@/lib/reconciliation/skattekonto-reconciliation";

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
  chain.in = (col: string, vals: unknown[]) => {
    filtered = filtered.filter((row) => vals.includes(row[col]));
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
    open_bank_rows: candidates.map((c) => ({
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

/**
 * A Supabase double over in-memory tables for the reads behind the figures below: eq/in/is/gte/lte/gt/lt filters,
 * .order() keys applied when the query runs (ascending, nulls last), .range() slicing so fetchAllRows' pages end,
 * .limit(), .single()/.maybeSingle(), and rpc(name) served from the table `rpc:<name>`. No writes: the callers below
 * never reach one.
 */
function memChain(data: Row[]) {
  let filtered = [...data];
  const orders: string[] = [];
  let lo = 0;
  let hi = Number.POSITIVE_INFINITY;
  const cmp = (a: unknown, b: unknown): number => {
    if (a === b) return 0;
    if (a === null || a === undefined) return 1;
    if (b === null || b === undefined) return -1;
    return (a as never) < (b as never) ? -1 : 1;
  };
  const rows = (): Row[] => {
    const sorted = [...filtered].sort((x, y) => {
      for (const key of orders) {
        const c = cmp(x[key], y[key]);
        if (c !== 0) return c;
      }
      return 0;
    });
    return hi === Number.POSITIVE_INFINITY
      ? sorted.slice(lo)
      : sorted.slice(lo, hi + 1);
  };
  const chain: Record<string, unknown> = {};
  const filter = (pred: (row: Row) => boolean) => {
    filtered = filtered.filter(pred);
    return chain;
  };
  chain.select = () => chain;
  chain.eq = (col: string, val: unknown) => filter((row) => row[col] === val);
  chain.in = (col: string, vals: unknown[]) =>
    filter((row) => vals.includes(row[col]));
  chain.is = (col: string, val: unknown) =>
    filter((row) => (row[col] ?? null) === val);
  chain.gte = (col: string, val: string) =>
    filter((row) => String(row[col]) >= val);
  chain.lte = (col: string, val: string) =>
    filter((row) => String(row[col]) <= val);
  chain.gt = (col: string, val: string) =>
    filter((row) => String(row[col]) > val);
  chain.lt = (col: string, val: string) =>
    filter((row) => String(row[col]) < val);
  chain.order = (col: string) => {
    orders.push(col);
    return chain;
  };
  chain.range = (from: number, to: number) => {
    lo = from;
    hi = to;
    return chain;
  };
  chain.limit = (n: number) => {
    hi = lo + n - 1;
    return chain;
  };
  chain.maybeSingle = () =>
    Promise.resolve({ data: rows()[0] ?? null, error: null });
  chain.single = () => {
    const found = rows();
    return Promise.resolve(
      found.length === 1
        ? { data: found[0], error: null }
        : { data: null, error: { message: "not found" } },
    );
  };
  // biome-ignore lint/suspicious/noThenProperty: PostgREST builders are thenables; the double has to be one too
  chain.then = (resolve: (val: unknown) => void) =>
    resolve({ data: rows(), error: null });
  return chain;
}

function memSupabase(tables: Record<string, Row[]>) {
  return {
    from: (table: string) => memChain(tables[table] ?? []),
    rpc: (name: string) => memChain(tables[`rpc:${name}`] ?? []),
  };
}

/**
 * getReconciliationStatus over a given answer of get_bank_reconciliation_facts (the RPC computes the sets in SQL; what is
 * recorded here is what the TS makes of them). No date window, so only an opening balance moves the floor and the ledger
 * balance before the window is 0; no settlements.
 */
export async function reconciliationStatus(
  facts: Row,
  currency: string,
  cashAccountId: string | null,
): Promise<unknown> {
  const supabase = {
    from: () => memChain([]),
    rpc: (name: string) => {
      if (name !== "get_bank_reconciliation_facts")
        throw new Error(`unexpected rpc ${name}`);
      return Promise.resolve({ data: facts, error: null });
    },
  };
  return getReconciliationStatus(
    supabase as never,
    "company-1",
    undefined,
    undefined,
    "1930",
    currency,
    cashAccountId ?? undefined,
  );
}

/** linkTransactionToVouchers with dryRun over in-memory tables: the resolved allocations or the refusal. */
export async function linkSplitDryRun(
  tables: Record<string, Row[]>,
  transactionId: string,
  allocations: never,
): Promise<unknown> {
  return linkTransactionToVouchers(
    memSupabase(tables) as never,
    "company-1",
    transactionId,
    allocations,
    "user-1",
    "1930",
    {
      dryRun: true,
    },
  );
}

/** gl-balance.ts' sumAccountBalance (with its options) over in-memory journal_entries and journal_entry_lines. */
export async function glAccountBalance(
  tables: Record<string, Row[]>,
  accountNumber: string,
  options: Record<string, string>,
): Promise<unknown> {
  return sumAccountBalance(
    memSupabase(tables) as never,
    "company-1",
    accountNumber,
    options,
  );
}

/** gl-balance.ts' findOpeningBalanceFloor over in-memory journal_entries, journal_entry_lines and fiscal_periods. */
export async function glOpeningBalanceFloor(
  tables: Record<string, Row[]>,
  accountNumber: string,
  cutoffDate: string,
): Promise<unknown> {
  return findOpeningBalanceFloor(
    memSupabase(tables) as never,
    "company-1",
    accountNumber,
    cutoffDate,
  );
}

/** getSkattekontoReconciliationStatus over in-memory tables: the 1630 nets per entry and the balance before the start. */
export async function skattekontoLedger(
  tables: Record<string, Row[]>,
  today: string,
): Promise<unknown> {
  const s = await getSkattekontoReconciliationStatus(
    memSupabase(tables) as never,
    "company-1",
    { today },
  );
  if (!s) return null;
  return {
    history_start: s.skattekonto?.history_start ?? null,
    ledger_balance_before_start:
      s.skattekonto?.ledger_balance_before_start ?? null,
    unmatched_ledger: s.items.unmatched_ledger
      .map((i) => [i.item_id, i.amount])
      .sort((a, b) => (String(a[0]) < String(b[0]) ? -1 : 1)),
  };
}
