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

/** Where the company's connection to the provider is. */
export type CollectionsConnectionState =
  | "connecting"
  | "needs_setup"
  | "active"
  | "disconnected";

export type CollectionsConnectionSubStatus =
  | "not_started"
  | "awaiting_terms"
  | "awaiting_signature"
  | "awaiting_kyc"
  | "in_review"
  | "rejected"
  | "disabled";

/** providerProfileSchema's shape. */
export interface ProviderProfile {
  /** Stable opaque slug; the installation stores it on its connection. */
  ref: string;
  /** The name the installation shows for the provider. */
  displayName: string;
  legalName: string;
  orgNumber: string | null;
  country: string;
  termsUrl: string | null;
  /** The terms version shown BEFORE onboarding; the consent records it. */
  termsVersion: string | null;
  privacyUrl: string | null;
  /** The provider's data processing or data sharing terms, if any. */
  dpaUrl: string | null;
  dpaVersion: string | null;
  /** The provider's own portal; null hides the link. */
  portalUrl: string | null;
  supportUrl: string | null;
  /** Term and notice period, in Swedish, shown at activation. */
  termsSummarySv: string | null;
  /** Who keeps which fees, and the fees on direct payments, in Swedish. */
  feeSummarySv: string | null;
}

/** collectionsFeaturesSchema's shape. */
export interface CollectionsFeatures {
  /** Where a handover may start. */
  startSteps: Array<"reminder" | "collection">;
  /** Days after handover during which a withdrawal costs nothing; null = unknown, so the installation always warns. */
  withdrawFreeDays: number | null;
  currencies: string[];
  debtorCountries: string[];
  /** Whether private persons may be debtors. */
  privateDebtors: boolean;
  minimumAmount: number | null;
  /** Whether the settlement document is a valid VAT invoice for the fees the provider withholds. */
  settlementIsVatInvoice: boolean;
  /** Whether the provider supports the call behind `approve_step`; while false the capability must not be offered. */
  stepApprovalAction: boolean;
}
