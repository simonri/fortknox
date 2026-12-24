// Port of Accounted's src/lib/transactions/outgoing-transaction-search.ts (banking.api.19, ported early by banking.delta.03).
import { dataRead } from "./page-reads";

/** Rows one picker request returns, with or without a search term. */
export const OUTGOING_PICKER_LIMIT = 200;

export interface UnmatchedOutgoingTransaction {
  id: string;
  date: string;
  description: string;
  amount: number;
  currency: string;
}

/**
 * Outgoing bank rows a supplier invoice can be registered as paid by: a
 * negative amount, no verifikat and no invoice or supplier invoice link yet.
 *
 * The picker (components/transactions/BankTransactionPicker) used to load the
 * newest OUTGOING_PICKER_LIMIT rows and filter them in the browser, so a
 * search could never find an older payment: it was simply not in the list. A
 * search term now goes to the database and matches the description across
 * every unmatched outgoing row, as the open-invoice picker does; without a
 * term the newest rows make the default view. `capped` says the answer came
 * back full. Fortknox: GET /transactions/unmatched-outgoing?q=, scoped to the
 * active company by the API; the query is pinned in
 * test_transactions_page_reads.py.
 */
export async function searchUnmatchedOutgoingTransactions(
  term: string,
): Promise<{ rows: UnmatchedOutgoingTransaction[]; capped: boolean }> {
  const trimmed = term.trim();
  const { data, error } = await dataRead<UnmatchedOutgoingTransaction[]>(
    `/transactions/unmatched-outgoing${trimmed ? `?${new URLSearchParams({ q: trimmed }).toString()}` : ""}`,
  );
  if (error) throw new Error(error.message);
  const rows = data ?? [];
  return { rows, capped: rows.length >= OUTGOING_PICKER_LIMIT };
}
