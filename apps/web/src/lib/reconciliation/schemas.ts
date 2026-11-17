/**
 * The browser's copy of Accounted's src/lib/reconciliation/schemas.ts types (reconciliation.api.03; the server side
 * is services/api/src/api/reconciliation/schemas.py). Accounted inferred them from its zod schemas; the web app only
 * needs the shapes, so they are spelled out here: ReconciliationAccount (the GET /reconciliation/accounts row the
 * Konton page lists, ledger.web.01) and ReconciliationItem / ReconciliationProposal (the items endpoint's rows,
 * which overview-rows.ts reads). The other schemas follow with the reconciliation web chunk.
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
};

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
