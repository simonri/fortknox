// GrantOperationType, GrantPosting and GrantReview of Accounted's src/lib/grants/types.ts (agent.api.17), copied ahead
// for Att göra's "Bokfört enligt regel" band (reports.web.01). The agent module takes the file over.

/** The operations a grant can cover today. */
export const GRANT_OPERATION_TYPES = [
  "categorize_transaction",
  "create_supplier_invoice_from_inbox",
] as const;
export type GrantOperationType = (typeof GRANT_OPERATION_TYPES)[number];

/** One posting a grant let through, as Att göra and the agent briefing list it. */
export interface GrantPosting {
  use_id: string;
  grant_id: string;
  grant_version: number;
  /** The operation the rule covers; categorize_transaction before migration 20261018100200. */
  operation_type: GrantOperationType;
  counterparty_label: string;
  /** A bank-line rule's business account; empty for a supplier-invoice rule (see item_lines). */
  account_number: string;
  /** A supplier-invoice rule's line bookings ('6212:25'); empty for a bank-line rule. */
  item_lines: string[];
  amount_limit_sek: number;
  grant_accepted_at: string;
  grant_revoked_at: string | null;
  pending_operation_id: string | null;
  transaction_id: string | null;
  /** The supplier invoice a supplier-invoice rule registered; null for a bank line. */
  supplier_invoice_id: string | null;
  /** The inbox item a supplier-invoice rule booked; null for a bank line. */
  inbox_item_id: string | null;
  journal_entry_id: string | null;
  voucher: string | null;
  entry_status: string | null;
  entry_date: string;
  amount_sek: number;
  /** After the commit: the posted lines touch exactly the grant's accounts, within its limit. Null when unchecked. */
  pattern_verified: boolean | null;
  committed_at: string | null;
  reviewed_at: string | null;
  /**
   * The agent that staged the operation the rule let through, and the person
   * it acted for (its pending_operations row). Read only when asked for
   * (loadGrantReview withAgents); null when not read or not found.
   */
  agent?: {
    actor_type: string;
    actor_label: string | null;
    user_id: string | null;
  } | null;
}

/** What the review surfaces read: the postings to look at and whether grants are paused. */
export interface GrantReview {
  postings: GrantPosting[];
  paused: boolean;
  /** The company has at least one active grant. */
  has_active_grants: boolean;
}
