/**
 * Accounted's packages/connect-contract/src/index.ts, in part: the collections enums the invoice page's web code reads
 * (invoicing.delta.01), as types (the actions also as a list). The zod schemas stay with the connector client on the API side.
 */

/** Where a case is, in provider-neutral terms. `unknown` keeps a provider state no mapping knows yet. */
export type CollectionsStage =
  | "registered"
  | "invoice_sent"
  | "reminder"
  | "collection"
  | "awaiting_decision"
  | "enforcement"
  | "payment_plan"
  | "monitoring"
  | "paused"
  | "closed_paid"
  | "closed_other"
  | "unknown";

export type CollectionsCloseReason =
  | "paid"
  | "withdrawn"
  | "credited"
  | "insolvent"
  | "bankrupt"
  | "deceased"
  | "moved_abroad"
  | "error"
  | "other";

/** The options of collectionsActionSchema. */
export const COLLECTIONS_ACTIONS = [
  /** Start reminders on a delivered invoice; `step` says where. */
  "start",
  "pause",
  "resume",
  "withdraw",
  "dispute",
  "contest_dispute",
  /** Approve a waiting reminder or collection notice (decision kinds approve_*). */
  "approve_step",
  /** The creditor confirms the debtor's "already paid". */
  "already_paid",
  /** The creditor answers the debtor's "already paid" with "not paid". */
  "confirm_not_paid",
  "approve_legal_action",
  "decline_legal_action",
] as const;

export type CollectionsAction = (typeof COLLECTIONS_ACTIONS)[number];

/** What an `awaiting_decision` case waits for. */
export type CollectionsDecisionKind =
  | "approve_reminder"
  | "approve_collection_notice"
  | "legal_action"
  | "legal_action_not_recommended"
  | "dispute"
  | "debtor_says_paid"
  | "other";
