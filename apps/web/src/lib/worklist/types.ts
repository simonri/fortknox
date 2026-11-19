/**
 * Owner-value stub (RULINGS ruling 1) of Accounted's src/lib/worklist/types.ts (agent.api.14): NEEDS_DOC_SOURCE_TYPES,
 * which the verifikat list (bookkeeping.web.01) reads to decide which rows can lack an underlag. Pinned by
 * apps/web/src/lib/worklist/types.test.ts; the agent module replaces this file with the port and keeps the value.
 *
 * Journal-entry source types that require underlag (BFL 5 kap 7 §). Source
 * types representing system-generated entries (VAT settlement, year-end,
 * currency revaluation, ...) are exempt by omission.
 */
export const NEEDS_DOC_SOURCE_TYPES = [
  "manual",
  "bank_transaction",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "import",
  // Webshop order bookings rest on the generated orderunderlag (#1881); an
  // entry whose underlag failed to attach must surface here.
  "webshop_order",
  // An inbox item booked directly (book-direct) rests on the item's archived
  // document; an item without one (error row, upload that never completed)
  // books a verifikat with no underlag and must surface here (#1317).
  "inbox_item",
] as const;

/**
 * Owner-value stub (RULINGS ruling 1), added by banking.web.02: the ExpensePayoutDue shape, verbatim, which the
 * transactions page's row type (components/transactions/transaction-types.ts potential_expense_payout) needs.
 */
export interface ExpensePayoutDue {
  /** employee_id, or `owner:<claimant_name trimmed and lower-cased>` for claims without one. */
  key: string;
  employee_id: string | null;
  claimant_name: string;
  /** 2893 (AB owner), 2018 (EF owner) or 2820 (employee). */
  liability_account: string;
  claim_count: number;
  /** The registered claims behind the total, in expense_date order. */
  claim_ids: string[];
  total_sek: number;
  /** ISO date of the oldest unpaid claim. */
  oldest_expense_date: string;
}
