/**
 * The browser's copy of Accounted's src/lib/reconciliation/schemas.ts types (reconciliation.api.03; the server side
 * is services/api/src/api/reconciliation/schemas.py). Accounted inferred them from its zod schemas; the web app only
 * needs the shapes, so they are spelled out here: ReconciliationAccount (the GET /reconciliation/accounts row the
 * Konton page lists, ledger.web.01) and ReconciliationItem / ReconciliationProposal (the items endpoint's rows,
 * which overview-rows.ts reads). reconciliation.web.01 added the rest the Avstämning page reads: ReconciliationStatus
 * (with BridgeLine, ReconciliationSignoff and the skattekonto / manual status blocks), ReconciliationAttachment, and
 * ResidualKind from src/lib/reconciliation/residual.ts (ManualMatchMode's residual picker). ledger.delta.01 added
 * the account's balance / balance_at and parseAccountKey, which the Konton list reads at the pin.
 */

export type ReconciliationAccount = {
  /** 'bank:<cash_account_id>' | 'skattekonto' | 'manual:<account_number>' (AccountKeySchema). */
  account_key: string;
  kind: "bank" | "skattekonto" | "manual";
  account_number: string;
  name: string;
  currency: string;
  logo_url: string | null;
  source: {
    type:
      | "psd2"
      | "bank_file"
      | "skatteverket_api"
      | "skatteverket_file"
      | "manual";
    /** ISO timestamp of the last successful sync / import; null when never. */
    synced_at: string | null;
    /** True when the outside truth is older than STALE_AFTER_DAYS. */
    stale: boolean;
  };
  status: {
    state: "reconciled" | "open" | "stale" | "not_configured";
    /** ISO timestamp the status was computed for (snapshot time or now). */
    as_of: string;
    unexplained_difference: number | null;
    open_counts: {
      proposed: number;
      unmatched_external: number;
      unmatched_ledger: number;
    };
  } | null;
  /** Another enabled cash account shares this IBAN and currency (reconnect duplicate). */
  superseded_by: string | null;
  /** through_date of the latest active sign-off, null when the account was never signed off. */
  signed_off_through?: string | null;
  /** Balance the outside last reported (bank or Skatteverket saldo); null when unknown, absent for manual accounts. */
  balance?: number | null;
  /** ISO timestamp of that balance; null when unknown. */
  balance_at?: string | null;
};

export const ACCOUNT_KEY_REGEX =
  /^(bank:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|skattekonto|manual:\d{4})$/;

export type ParsedAccountKey =
  | { kind: "bank"; cashAccountId: string }
  | { kind: "skattekonto" }
  | { kind: "manual"; accountNumber: string };

export function parseAccountKey(key: string): ParsedAccountKey | null {
  if (!ACCOUNT_KEY_REGEX.test(key)) return null;
  if (key === "skattekonto") return { kind: "skattekonto" };
  if (key.startsWith("bank:"))
    return { kind: "bank", cashAccountId: key.slice("bank:".length) };
  return { kind: "manual", accountNumber: key.slice("manual:".length) };
}

export type ReconciliationItemBucket =
  | "proposed"
  | "unmatched_external"
  | "unmatched_ledger"
  | "matched"
  | "ignored"
  | "upcoming";

export type ReconciliationItemAction =
  | "match"
  | "unmatch"
  | "book"
  | "ignore"
  | "unignore"
  | "review";

/** One verifikat of a set proposal: its bank leg in the row's direction, positive, in the account currency. */
export type ReconciliationProposalVoucher = {
  journal_entry_id: string;
  voucher_number: number | null;
  voucher_series: string | null;
  entry_date: string;
  description: string;
  amount: number;
};

export type ReconciliationProposal = {
  journal_entry_id: string;
  voucher_number: number | null;
  voucher_series: string | null;
  entry_date: string;
  description: string;
  entry_status: "draft" | "posted" | "reversed";
  confidence: number;
  reasons: string[];
  /**
   * Present when the proposal is an explaining SET of unlinked verifikat whose
   * bank legs sum exactly to the row (#2293, computed at read time): the row
   * is linked to all of them (1:N) and journal_entry_id is the first. Length 1
   * is one voucher of the exact amount the 1:1 matcher missed (dated 4 to 7
   * days off). Absent on persisted 1:1 proposals.
   */
  vouchers?: ReconciliationProposalVoucher[];
  /**
   * Skattekonto only: present when several open Skatteverket rows settle this
   * verifikat together (one combined 1630 line for avdragen skatt +
   * arbetsgivaravgift, crm#128). Every row id of the group, this one
   * included; apply them as ONE pair (external_ids = this list), all or
   * nothing.
   */
  external_ids?: string[];
};

export type ReconciliationItem = {
  /** Qualified id of the row on its side: skattekonto_transaction_id, transaction_id or journal_entry_id. */
  item_id: string;
  item_type: "skattekonto_transaction" | "transaction" | "journal_entry";
  side: "external" | "ledger";
  bucket: ReconciliationItemBucket;
  date: string;
  description: string;
  /** Signed amount in the account's natural direction (debit positive on the ledger side). */
  amount: number;
  currency: string;
  voucher_number?: number | null;
  voucher_series?: string | null;
  entry_status?: "draft" | "posted" | "reversed";
  /** Linked counterpart on the other side, when any. */
  linked_journal_entry_id?: string | null;
  /** The linked verifikat's date, label and text, so the ledger side reads as a verifikat and not as an id. */
  linked_entry?: {
    entry_date: string;
    voucher_series: string | null;
    voucher_number: number | null;
    description: string;
  } | null;
  /** Why a linked row is not counted as settled (the entry was reversed or is still a draft). */
  link_problem?: "entry_reversed" | "entry_draft" | "entry_missing" | null;
  proposal?: ReconciliationProposal | null;
  /** Ledger line dated within AWAITING_EXTERNAL_DAYS of the snapshot: the outside side may simply not have posted it yet. */
  awaiting_external?: boolean;
  actions: ReconciliationItemAction[];
};

export type ReconciliationKind = "bank" | "skattekonto" | "manual";

export type ReconciliationState =
  | "reconciled"
  | "open"
  | "stale"
  | "not_configured";

/** The latest active sign-off on an account: "avstämt t.o.m. through_date" with the numbers as they stood. */
export type ReconciliationSignoff = {
  id: string;
  account_key: string;
  through_date: string;
  external_balance: number | null;
  ledger_balance: number | null;
  unexplained_difference: number | null;
  note: string | null;
  signed_by: string;
  signed_at: string;
  reopened_at: string | null;
  reopened_by: string | null;
  reopen_reason: string | null;
};

/** One underlag file attached to an account's balansdag (account_reconciliation_attachments). */
export type ReconciliationAttachment = {
  id: string;
  account_key: string;
  through_date: string;
  file_name: string;
  mime_type: string;
  size_bytes: number;
  sha256: string;
  note: string | null;
  uploaded_by: string;
  uploaded_at: string;
  removed_at: string | null;
  removed_by: string | null;
  removed_reason: string | null;
};

/** One explanatory line of the bridge: label + amount + the filter that lists its rows. */
export type BridgeLine = {
  key: string;
  label_sv: string;
  label_en: string;
  amount: number;
  count: number | null;
  /** Bucket to request from the items endpoint to see these rows, when any. */
  items_bucket: string | null;
};

export type SkattekontoStatusBlock = {
  saldo_skatteverket: number | null;
  /** ISO timestamp of the saldo snapshot; null when never synced. */
  fetched_at: string | null;
  /** Start of the comparable history: the earliest SKV-posted row we hold, or the 1630 IB date when that is later. */
  history_start: string | null;
  /** saldo_at_start - ledger balance before history_start. Null without a snapshot. */
  opening_difference: number | null;
  upcoming_count: number;
  upcoming_total: number;
  ledger_balance_before_start: number | null;
};

/** A specification the system keeps for a manual account, in ledger sign (debit positive). */
export type ManualSpecification = {
  provider: "ar" | "ap" | "vacation";
  label_sv: string;
  label_en: string;
  amount: number;
  /** Foreign-currency rows left out for lack of a rate (see lib/reports/ar-reconciliation.ts). */
  unconverted_fx_count: number;
};

export type ManualStatusBlock = {
  period_id: string;
  period_start: string;
  period_end: string;
  /** IB, movement and UB through the balansdag, debit positive (lib/reconciliation/manual-reconciliation.ts). */
  opening_balance: number;
  movement: number;
  closing_balance: number;
  /** Null for accounts whose outside balance the signer states at sign-off. */
  specification: ManualSpecification | null;
};

export type ReconciliationStatus = {
  account_key: string;
  kind: ReconciliationKind;
  account_number: string;
  currency: string;
  window: { from: string | null; to: string | null };
  as_of: string;
  stale: boolean;
  /** What the outside says (bank balance or Skatteverket saldo); null when unknown. */
  external_balance: number | null;
  /** What the ledger says on the account (balance for skattekonto, period movement for bank). */
  ledger_balance: number | null;
  difference: number | null;
  unexplained_difference: number | null;
  is_reconciled: boolean;
  bridge: BridgeLine[];
  counts: {
    proposed: number;
    unmatched_external: number;
    unmatched_ledger: number;
    matched: number;
    ignored: number;
  };
  skattekonto: SkattekontoStatusBlock | null;
  /** Today's bank status fields, unchanged, for the bank kind (see bank-reconciliation.ts). */
  bank: Record<string, unknown> | null;
  /** Balances and specification for the manual kind; absent on the other kinds. */
  manual?: ManualStatusBlock | null;
  /** Latest active sign-off on the account (lib/reconciliation/signoff.ts); null when none. */
  signoff?: ReconciliationSignoff | null;
};

/** src/lib/reconciliation/residual.ts:ResidualKind (the server side is services/api/src/api/reconciliation/residual_kinds.py). */
export type ResidualKind =
  | "bank_fee"
  | "rounding"
  | "interest_income"
  | "interest_expense";
