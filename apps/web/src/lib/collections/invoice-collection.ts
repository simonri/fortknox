// The part of Accounted's src/lib/collections/invoice-collection.ts the web reads: the handover checklist as
// GET /invoices/{id}/collection answers it.
import type { EligibilityBlock, EligibilityHintCode } from "./eligibility";

export interface BankCheckCandidate {
  transactionId: string;
  date: string;
  amount: number;
  description: string;
  reason: "hint" | "reference" | "name";
  dismissed: boolean;
}

export interface BankCheckView {
  outcome: "pass" | "candidates" | "stale" | "no_bank";
  freshness: "fresh" | "stale" | "no_bank";
  lastSyncedAt: string | null;
  accounts: Array<{
    name: string | null;
    ledgerAccount: string;
    syncedAt: string | null;
    fresh: boolean;
    connected: boolean;
  }>;
  candidates: BankCheckCandidate[];
}

export interface CollectionReadinessView {
  eligible: boolean;
  blocks: EligibilityBlock[];
  hints: EligibilityHintCode[];
  invoiceNumber: string | null;
  dueDate: string;
  overdueDays: number;
  claim: { amount: number; vatAmount: number; remaining: number };
  /** A ROT/RUT invoice: the claim is the customer's share only. */
  rotRut: boolean;
  customer: {
    id: string | null;
    name: string | null;
    kind: "business" | "private";
    missingAddress: string[];
    /** private: whether a valid personnummer will be sent. */
    identity: "ok" | "missing" | "invalid" | "not_needed";
  };
  deliveryAttestation: "not_delivered" | "imported" | null;
  responseAttestation: "disputed" | "marked_paid" | null;
  reminderFee: { agreed: boolean; since: string | null };
  bankCheck: BankCheckView;
  startSteps: Array<"reminder" | "collection">;
  defaultStartStep: "reminder" | "collection";
  minimumAmount: number;
  /** The invoice was delivered through the provider and is watched: the dialog starts reminders on that claim. */
  watching: boolean;
  /** Days after handover within which a withdrawal is free; null = unknown (the withdraw dialog always warns). */
  withdrawFreeDays: number | null;
}
