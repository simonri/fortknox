/**
 * Type stub of Accounted's src/lib/cash-accounts/ledger-suggestion-view.ts (banking.api.13): the suggestion shape
 * useBankLedgerSuggestions hands out (web_shell.web.06). The types are the TS's own, with ledger-evidence's
 * LedgerEvidenceBasis and LedgerSuggestionKind as strings until banking ports them; the sentence builders come with
 * the owner.
 */

/** One bank account of a suggestion. */
export interface LedgerSuggestionAccount {
  cash_account_id: string;
  connection_id: string;
  /**
   * The account's uid in its bank connection's account list, which the bank
   * picker and its save key on. Null when the account is not in that list.
   */
  uid: string | null;
  /** "••4417": the IBAN tail, or the account's name when it has no IBAN. */
  label: string;
  /** The ledger account the bank account books on now. */
  from_ledger: string;
  from_ledger_name: string | null;
  /** The ledger account the books say it belongs on. */
  to_ledger: string;
  to_ledger_name: string | null;
  /** Null for the account that only makes room in a one-sided swap. */
  basis: string | null;
  /** Unbooked bank transactions of the account already booked on to_ledger. */
  hits: number;
  /** The day the bank balance equals the balance of to_ledger, when it does. */
  balance_date: string | null;
  /** Bank transactions already booked on from_ledger: those verifikat stay there. */
  booked_rows: number;
}

/** The body the bank picker sends to PATCH /api/extensions/ext/enable-banking/accounts. */
export interface LedgerSelectionRequest {
  connection_id: string;
  enabled_uids: string[];
  account_mappings: Array<{ uid: string; ledger_account: string }>;
}

export interface LedgerSuggestionView {
  /** Stable for the same change, so a fresh read can find it again. */
  id: string;
  kind: string;
  accounts: LedgerSuggestionAccount[];
  selection: LedgerSelectionRequest | null;
  /** The connection is active and `selection` exists: one click applies it. */
  one_click: boolean;
  two_connections: boolean;
}
