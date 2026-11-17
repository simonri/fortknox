import { PortStub } from "@/lib/port-stub";

/**
 * Stubs of Accounted's src/lib/bookkeeping/account-search.ts (ledger.api.01). correction-line-account
 * (bookkeeping.api.04) compares a line description with the previous account's name through foldText; AccountCombobox
 * (bookkeeping.web.03) indexes the chart through buildAccountIndex and searches it per keystroke through
 * searchAccounts. The types are copied as they are. Ledger replaces the file with the port. Rows:
 * docs/port/manifest/stubs/bookkeeping.csv.
 */

/** Minimal shape both an active BASAccount and a catalog row satisfy. */
export interface SearchableAccount {
  account_number: string;
  account_name: string;
  account_class: number;
  description?: string | null;
}

/**
 * A chart row as served by /api/bookkeeping/accounts: a SearchableAccount
 * that may also carry the chart's is_active flag.
 */
export interface ChartAccountLike extends SearchableAccount {
  is_active?: boolean | null;
}

/** A single result row the combobox renders. */
export interface AccountSearchItem {
  account_number: string;
  account_name: string;
  account_class: number;
  /** true = already in the company's chart; false = catalog-only (activates on commit). */
  isActive: boolean;
}

export interface AccountIndexEntry {
  item: AccountSearchItem;
  /** Folded "number name description": the text every token is matched against. */
  haystack: string;
  /** Folded name only: used for "starts with" / name-hit ranking. */
  nameFolded: string;
}

export function foldText(_input: string): string {
  throw new PortStub("src/lib/bookkeeping/account-search.ts:foldText");
}

export function buildAccountIndex(_opts: {
  active: SearchableAccount[];
  catalog?: SearchableAccount[];
}): AccountIndexEntry[] {
  throw new PortStub("src/lib/bookkeeping/account-search.ts:buildAccountIndex");
}

export function searchAccounts(
  _index: AccountIndexEntry[],
  _query: string,
  _limit?: number,
): AccountSearchItem[] {
  throw new PortStub("src/lib/bookkeeping/account-search.ts:searchAccounts");
}
