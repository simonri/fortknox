// The browser half of Accounted's src/lib/parties/register.ts (parties.api.02; the register reads are the API's,
// services/api/src/api/parties/register.py): the JSON shapes GET /parties and GET /parties/{id} answer with, copied
// type-only for the web by parties.web.01. ObservedParty['rhythm'] (observed.ts) and ObservedParty['label'] are
// spelled inline.

import type { SuggestionReason } from "./suggest";

export type RegisterView = "suggested" | "observed" | "all";
export type PartyRole = "supplier" | "customer";
export type RegisterPeriod = "12m" | "all";

type Rhythm =
  | "weekly"
  | "monthly"
  | "quarterly"
  | "yearly"
  | "irregular"
  | null;

export interface PartyRoleLink {
  customerId: string | null;
  supplierId: string | null;
}

export interface LedgerStats {
  occurrences: number;
  expenseSek: number;
  revenueSek: number;
  firstSeen: string | null;
  lastSeen: string | null;
  cadenceDays: number | null;
  rhythm: Rhythm;
  dominantAccount: string | null;
  /** The BAS name of that account, so a chip never shows a bare number. */
  dominantAccountName: string | null;
  dominantShare: number | null;
  variants: string[];
}

export interface RegisterRow {
  id: string;
  displayName: string;
  orgNumber: string | null;
  kind: string;
  status: "confirmed" | "suggested";
  roles: PartyRoleLink;
  stats: LedgerStats | null;
  /** Sales invoices for a customer role; supplier invoices for a supplier role. */
  invoiceCount: number;
  reason: SuggestionReason | null;
  /** Live parties sharing this party's core name: a merge question, never a merge. */
  similar: Array<{ id: string; displayName: string }>;
  /** What confirming this suggestion creates, read from which side of the ledger it sits on. */
  defaultRoles: PartyRole[];
  createdAt: string;
  /**
   * ISO 3166-1 alpha-2 read out of the voucher text or a register. Anything
   * but SE means SCB cannot hold the party, so the queue says so instead of
   * offering a search that cannot succeed.
   */
  country: string | null;
}

export interface ObservedRow {
  key: string;
  name: string;
  stats: LedgerStats;
  label: string;
}

export interface RegisterCounts {
  suggested: number;
  /** Suggestions whose default role includes supplier / customer (a row can count in both). */
  suggestedSuppliers: number;
  suggestedCustomers: number;
  observed: number;
  confirmed: number;
}

export interface Register {
  counts: RegisterCounts;
  rows: RegisterRow[];
  observed: ObservedRow[];
  /** Observed keys the pre-classifier calls a category: unattributed spend. */
  generic: { count: number; expenseSek: number; examples: string[] };
  period: RegisterPeriod;
  /** Whether this environment can fetch registry facts from SCB (gates the dossier button). */
  scbConfigured: boolean;
}

export interface PartyFact {
  id: string;
  field: string;
  value: unknown;
  rank: string;
  source: string;
  reference: Record<string, unknown> | null;
  fetchedAt: string | null;
  recordedAt: string;
}

export interface PartyIdentity {
  id: string;
  scheme: string;
  value: string;
  status: "known" | "unverified";
  source: string;
  firstSeen: string | null;
  lastSeen: string | null;
  seenCount: number;
}

export interface PartyDecision {
  id: string;
  kind: string;
  note: string | null;
  createdAt: string;
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
}

export interface PartyVoucher {
  id: string;
  entryDate: string;
  description: string;
  voucher: string;
  amount: number;
}

export interface Dossier {
  party: RegisterRow & {
    aliasKeys: string[];
    legalName: string | null;
    vatNumber: string | null;
  };
  facts: PartyFact[];
  identities: PartyIdentity[];
  decisions: PartyDecision[];
  vouchers: PartyVoucher[];
  similar: Array<{
    id: string;
    displayName: string;
    orgNumber: string | null;
    status: string;
  }>;
}
