/**
 * The browser's copy of Accounted's src/lib/reconciliation/schemas.ts types (reconciliation.api.03; the server side
 * is services/api/src/api/reconciliation/schemas.py). Accounted inferred them from its zod schemas; the web app only
 * needs the shapes, so they are spelled out here: ReconciliationAccount (the GET /reconciliation/accounts row the
 * Konton page lists, ledger.web.01) and ReconciliationItem / ReconciliationProposal (the items endpoint's rows,
 * which overview-rows.ts reads). reconciliation.web.01 added the rest the Avstämning page reads: ReconciliationStatus
 * (with BridgeLine, ReconciliationSignoff and the skattekonto / manual status blocks), ReconciliationAttachment, and
 * ResidualKind from src/lib/reconciliation/residual.ts (ManualMatchMode's residual picker). ledger.delta.01 added
 * the account's balance / balance_at and parseAccountKey, which the Konton list reads at the pin.
 * reconciliation.delta.01 brought the item, settlement and skattekonto fields to the pin and added BankBalanceCheck
 * (src/lib/reconciliation/bank-balance-check.ts) and the sign-off's SignoffBankBalance / SignoffWarning
 * (src/lib/reconciliation/signoff.ts).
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
  | "upcoming"
  /**
   * Only when asked for by name: rows dated before history_start, outside
   * the bridge and its counts. Skattekonto: open rows the 1630 ingående
   * balans carries (crm#1153). Bank: verifikat with no bank link dated before
   * the first day the bank side covers (bank.history_start, crm#1221); no
   * bank row can match them until older bank history is imported.
   */
  | "before_history";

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
   * days off). Absent on persisted 1:1 proposals. Apply with explicit pairs
   * (journal_entry_ids = every voucher) or use_proposals, which links the
   * listing's own proposals (crm#1668).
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

/**
 * A ledger-only settlement a verifikat belongs to: verifikat on the account
 * that take each other out (a wrong verifikat and its hand-made rättelse).
 */
export type ReconciliationSettlement = {
  /** Undo with DELETE .../links/{settlement_id}. */
  settlement_id: string;
  /**
   * settled: the settlement holds and the verifikat is listed under matched.
   * broken: another verifikat of it has since been linked to a bank row,
   * makulerat or changed, so this one is unmatched again until the settlement
   * is undone.
   */
  state: "settled" | "broken";
  settled_at: string;
  settled_by: string;
  /** The other verifikat of the settlement, each with the amount it was settled at (debit positive). */
  counterparts: Array<{
    journal_entry_id: string;
    voucher_series: string | null;
    voucher_number: number | null;
    entry_date: string | null;
    amount: number;
  }>;
};

export type ReconciliationItem = {
  /** Qualified id of the row on its side: skattekonto_transaction_id, transaction_id or journal_entry_id. */
  item_id: string;
  item_type: "skattekonto_transaction" | "transaction" | "journal_entry";
  side: "external" | "ledger";
  bucket: ReconciliationItemBucket;
  date: string;
  description: string;
  /** Signed amount in the account's natural direction (debit positive on the ledger side), in `currency`. */
  amount: number;
  /**
   * The currency `amount` is in. A bank row is in the account's currency. A
   * verifikat on a foreign account is too when its lines state their amount
   * in it; otherwise it is listed in SEK and says so.
   */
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
  /**
   * Bank ledger rows only: the verifikat could be the account's opening
   * balance (booked manually or by import, dated on its fiscal year's first
   * day, no bank link), so "Märk som IB" applies. False for a verifikat dated
   * in the year: a rättelse or payment is a movement, never an IB.
   */
  ib_eligible?: boolean;
  /**
   * Skattekonto ledger rows only: Skatteverket rows are linked to this
   * verifikat without explaining all of it. `amount` is then what remains:
   * entry_amount - linked_amount, in ledger sign, of either sign.
   */
  partially_linked?: {
    /** The verifikat's whole net on 1630. */
    entry_amount: number;
    /** Sum of the Skatteverket rows linked to it. */
    linked_amount: number;
    linked_count: number;
  };
  /**
   * Skattekonto ledger rows only: Skatteverket rows point at this verifikat
   * without being counted in the comparison yet, so `amount` does not
   * subtract them. `amount` here is their sum; external_ids lists at most 20.
   */
  held_by_uncounted_rows?: {
    count: number;
    amount: number;
    external_ids: string[];
  };
  /**
   * Skattekonto outside rows only: the event is already in the ledger through
   * verifikat on 1630 that no row is linked to (see skattekonto.covered).
   * Link it; booking it would record it a second time.
   */
  covered_by_ledger?: boolean;
  /** Bucket before_history: the row is dated before history_start and counts in no bridge line. */
  before_history?: boolean;
  /** Ledger rows: the settlement the verifikat is part of, when any (bank, and the skattekonto's 1:N links). */
  settlement?: ReconciliationSettlement | null;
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
  /**
   * Why saldo_skatteverket is null: 'not_connected' when the company has no
   * Skatteverket connection (crm#1701), 'not_fetched' when none was fetched
   * yet. Null when the saldo is known.
   */
  saldo_missing_reason?: "not_connected" | "not_fetched" | null;
  /** ISO timestamp of the saldo snapshot; null when never synced or not connected. */
  fetched_at: string | null;
  /** Start of the comparable history: the earliest SKV-posted row we hold, or the 1630 IB date when that is later. */
  history_start: string | null;
  /** saldo_at_start - ledger balance before history_start. Null without a snapshot. */
  opening_difference: number | null;
  upcoming_count: number;
  upcoming_total: number;
  ledger_balance_before_start: number | null;
  /** Open Skatteverket rows dated before history_start: what the item bucket before_history lists. */
  before_history_count?: number;
  before_history_total?: number;
  /**
   * Set when unbooked Skatteverket rows are already in the ledger through
   * verifikat on 1630 that no row is linked to. Booking such a row records it
   * twice: link the rows to the verifikat instead (allow_remainder when the
   * sums differ).
   */
  covered?: {
    through_date: string;
    kind: "events_equal" | "ledger_agrees";
    event_count: number;
    event_total: number;
    /** The unlinked verifikat on 1630 up to through_date, largest first (at most 10). */
    journal_entry_ids: string[];
    entry_count: number;
  } | null;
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

/** src/lib/reconciliation/bank-balance-check.ts:BankBalanceCheck, on the bank status as `balance_check`. */
export type BankBalanceCheck = {
  /** The bank's day for its balance (bankBalanceDay): both sides are read at its end. */
  as_of: string;
  /**
   * When the balance was fetched (cash_accounts.balance_updated_at); null when
   * it is the balance after the bank's last row through as_of (checkBankBalance
   * with `on`).
   */
  fetched_at: string | null;
  /** The bank's type for its balance (closingBooked, CLBD, expected, ...); null when it gave no day or the balance is a row's. */
  balance_type: string | null;
  bank_balance: number;
  /** Booked balance (debit minus credit) on the account at the end of as_of, as the balance sheet reads it. */
  booked_balance: number;
  /** bank_balance - booked_balance. */
  difference: number;
  /** Bank rows through as_of without a verifikat: money the bank moved and the books have not. */
  unbooked: { count: number; total: number };
  /**
   * The bank's balance before its first row through as_of (its balance less
   * every non-ignored row since) against the booked balance the day before.
   * Null when the bank has no row through as_of, or when no fiscal year holds
   * that day.
   */
  before_history: {
    history_start: string;
    bank_balance: number;
    booked_balance: number;
    difference: number;
  } | null;
  /** Rows ignored through as_of: outside every sum above, counted for review. */
  ignored: { count: number; total: number };
  /** difference - unbooked.total - before_history.difference. */
  rest: number;
};

export type SignoffWarningCode = "BANK_BALANCE_DIFFERS" | "NO_BANK_BALANCE";

/** What the signer should see beside a sign-off; never a refusal. */
export type SignoffWarning = {
  code: SignoffWarningCode;
  /** Plain Swedish, for the signer. */
  message: string;
};

/**
 * Bank accounts: the bank's own balance against the booked balance on the
 * account at the end of the through-date, as the bank balance check reads
 * them (bank-balance-check.ts). Shown and warned about, never judged.
 */
export type SignoffBankBalance = {
  as_of: string;
  /** What the bank reported for the day, else the balance after its last row through it; null when the feed has none. */
  bank_balance: number | null;
  /** Booked balance at the end of as_of, opening balance included; null when it cannot be read in the account's currency. */
  booked_balance: number | null;
  /** bank_balance - booked_balance; null when either is unknown. */
  difference: number | null;
  /** Bank rows through as_of without a verifikat (BankBalanceCheck.unbooked); null without a comparison. */
  unbooked: { count: number; total: number } | null;
  /**
   * The part of the difference from before the bank's first row
   * (BankBalanceCheck.before_history): usually an opening balance that never
   * reached the books. Null without a comparison or a first row.
   */
  before_history: { history_start: string; difference: number } | null;
  /** The rest of the difference (BankBalanceCheck.rest); null without a comparison. */
  rest: number | null;
};
