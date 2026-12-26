/**
 * The skattekonto matcher over whole books: the bulk matcher, the booking guard's twin search and the ticked selection's candidates, each
 * reading through an in-memory PostgREST that knows the filters they use. Another filter is a TypeError, never one silently dropped.
 * Python: skattekonto_match.py over the same books.
 */
import type { SupabaseClient } from "@supabase/supabase-js";
import {
  findGroupMatchCandidates,
  findLedgerTwinCandidates,
  findMatchSuggestionsBulkOrNull,
  type SkattekontoMatchCandidate,
} from "@/extensions/general/skatteverket/lib/skattekonto-match";

type Row = Record<string, unknown>;

class Read implements PromiseLike<{ data: Row[]; error: null }> {
  constructor(private rows: Row[]) {}
  private where(test: (row: Row) => boolean): this {
    this.rows = this.rows.filter(test);
    return this;
  }
  select = () => this;
  eq = (column: string, value: unknown) =>
    this.where((row) => row[column] === value);
  is = this.eq;
  in = (column: string, values: readonly unknown[]) =>
    this.where((row) => values.includes(row[column]));
  gte = (column: string, value: string) =>
    this.where((row) => String(row[column]) >= value);
  lte = (column: string, value: string) =>
    this.where((row) => String(row[column]) <= value);
  order(column: string): this {
    this.rows = [...this.rows].sort((a, b) =>
      String(a[column]) < String(b[column]) ? -1 : 1,
    );
    return this;
  }
  range(from: number, to: number): this {
    this.rows = this.rows.slice(from, to + 1);
    return this;
  }
  // biome-ignore lint/suspicious/noThenProperty: supabase-js builders are thenables
  then: PromiseLike<{ data: Row[]; error: null }>["then"] = (done, failed) =>
    Promise.resolve({ data: structuredClone(this.rows), error: null }).then(
      done,
      failed,
    );
}

type BookRow = {
  id: string;
  transaktionsdatum: string;
  transaktionstext: string;
  belopp_skatteverket: number;
  journal_entry_id: string | null;
};
type BookEntry = {
  id: string;
  voucher_number: number;
  entry_date: string;
  description: string;
  lines: [account: string, debit: number, credit: number][];
};
/** A company's skattekonto rows and verifikat, and the verifikat of the salary run each declared month names. */
type Books = {
  rows: BookRow[];
  entries: BookEntry[];
  declared: Record<string, string>;
};

const COMPANY = "company-1";
const ACCOUNT = "1630";

function databaseOf(books: Books): SupabaseClient {
  const months = Object.entries(books.declared);
  const tables = {
    skattekonto_transactions: books.rows.map((row) => ({
      ...row,
      company_id: COMPANY,
      status: "booked",
      is_ignored: false,
    })),
    journal_entries: books.entries.map(({ lines: _, ...entry }) => ({
      ...entry,
      company_id: COMPANY,
      voucher_series: "A",
      status: "posted",
      reverses_id: null,
      reversed_by_id: null,
    })),
    journal_entry_lines: books.entries.flatMap((entry) =>
      entry.lines.map(
        ([account_number, debit_amount, credit_amount], index) => ({
          id: `${entry.id}-${index}`,
          journal_entry_id: entry.id,
          account_number,
          debit_amount,
          credit_amount,
        }),
      ),
    ),
    account_reconciliation_settlements: [],
    agi_declarations: months.map(([month]) => ({
      company_id: COMPANY,
      period_year: Number(month.slice(0, 4)),
      period_month: Number(month.slice(5)),
      salary_run_id: `run-${month}`,
    })),
    salary_runs: months.map(([month, entryId]) => ({
      id: `run-${month}`,
      company_id: COMPANY,
      salary_entry_id: null,
      avgifter_entry_id: entryId,
      vacation_entry_id: null,
    })),
  };
  return {
    from: (table: keyof typeof tables) => new Read(tables[table]),
  } as unknown as SupabaseClient;
}

/** The candidate without the verifikat's own columns. An optional field Accounted left out reads as its empty value, a flag as null. */
const summary = (candidate: SkattekontoMatchCandidate) => ({
  entry: candidate.journal_entry_id,
  amount: candidate.matched_amount,
  side: candidate.matched_side,
  agi: candidate.matched_via_agi_period ?? null,
  entry_total: candidate.matched_via_entry_total ?? null,
  combined_with: (candidate.combined_with ?? []).map((row) => row.id),
  combined_total: candidate.combined_total ?? null,
  joins: candidate.joins_linked_count ?? 0,
});

/** What the bulk matcher proposes, the twins the booking guard sees, and the candidates for the selection. */
export async function matchBooks(books: Books, selection: string[]) {
  const supabase = databaseOf(books);
  const open = books.rows.filter((row) => !row.journal_entry_id);
  const proposed = await findMatchSuggestionsBulkOrNull(
    supabase,
    COMPANY,
    books.rows,
    ACCOUNT,
  );
  if (!proposed) throw new Error("a read failed");
  const twins = await findLedgerTwinCandidates(
    supabase,
    COMPANY,
    open,
    ACCOUNT,
  );
  const group = await findGroupMatchCandidates(
    supabase,
    COMPANY,
    selection,
    ACCOUNT,
  );
  return {
    proposed: Object.fromEntries(
      [...proposed].map(([id, candidate]) => [id, summary(candidate)]),
    ),
    twins: Object.fromEntries(
      [...twins].map(([id, candidates]) => [id, candidates.map(summary)]),
    ),
    group: group.candidates.map(summary),
  };
}
