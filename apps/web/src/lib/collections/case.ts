// The part of Accounted's src/lib/collections/case.ts the web reads: the case as GET /invoices/{id}/collection answers it, with
// the views of bank-sweep.ts and forwarding.ts it carries. The rest is services/api/src/api/invoices/collections_case.py.
import type {
  CollectionsAction,
  CollectionsCloseReason,
  CollectionsDecisionKind,
  CollectionsStage,
} from "./connect-contract";
import type { BankCheckCandidate } from "./invoice-collection";

export type SubmissionStatus =
  | "preparing"
  | "submitted"
  | "registered"
  | "failed";

/** A bank row that may pay the invoice, still unanswered. */
export interface PossiblePaymentView {
  id: string;
  transactionId: string;
  date: string;
  amount: number;
  reason: BankCheckCandidate["reason"];
  /** What the sweep did at the provider. */
  pauseState:
    | "pending"
    | "paused"
    | "already_paused"
    | "unavailable"
    | "failed";
}

/** A forward a person should know about. */
export interface ForwardIssueView {
  id: string;
  kind: "payment" | "credit_note";
  /**
   * failed:   the drain gave up (Att göra until retried or marked handled).
   * excess:   part of it is above what the provider still claims, so the
   *           customer may have paid twice (Att göra until marked handled).
   * retrying: the last attempt failed and the next one is scheduled.
   */
  issue: "failed" | "excess" | "retrying";
  /** Whether the report or its revert (the payment was removed) is the one that failed. */
  operation: "report" | "revert";
  amount: number;
  ignoredAmount: number | null;
  paymentDate: string;
  lastError: string | null;
}

/** The case as the invoice page renders it. */
export interface CollectionCaseView {
  id: string;
  invoiceId: string;
  origin: "handover" | "batch" | "distribution";
  startStep: "invoice" | "reminder" | "collection";
  submissionStatus: SubmissionStatus;
  caseNumber: string | null;
  merged: boolean;
  stage: CollectionsStage;
  decisionKind: CollectionsDecisionKind | null;
  isOpen: boolean;
  closeReason: CollectionsCloseReason | null;
  providerStateLabel: string | null;
  nextActionDate: string | null;
  nextActionLabel: string | null;
  actions: CollectionsAction[];
  claimAmount: number;
  outstandingPrincipal: number | null;
  outstandingTotal: number | null;
  pausedBySweep: boolean;
  /** Why the ledger paused the case on its own (with pausedBySweep). */
  pauseReason: "possible_payment" | "outstanding_mismatch" | null;
  /** The provider claims a different principal than the books expect (reconcile.ts); null while they agree. */
  outstandingMismatch: { provider: number; expected: number } | null;
  /** Bank rows the sweep found that may pay the invoice, still unanswered (bank-sweep.ts). */
  possiblePayments: PossiblePaymentView[];
  openedAt: string;
  closedAt: string | null;
  lastSyncedAt: string | null;
  syncError: string | null;
  /** Payment and credit-note reports to the provider a person should know about (forwarding.ts). */
  forwardIssues: ForwardIssueView[];
  /**
   * A payment or credit-note report is on its way to the provider: the
   * amounts shown predate it, and the page reads the case again shortly.
   */
  forwardsInFlight: boolean;
  events: Array<{
    id: string;
    occurredAt: string;
    kind: string;
    stageFrom: string | null;
    stageTo: string | null;
    direction: "to_debtor" | "from_debtor" | "internal" | null;
    label: string;
    /** For a row the ledger wrote itself: the message key its label stands for. */
    labelKey: string | null;
    amount: number | null;
  }>;
}
