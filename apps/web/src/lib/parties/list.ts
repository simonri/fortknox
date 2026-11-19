// The browser half of Accounted's src/lib/parties/list.ts (parties.api.02; the list is built by the API,
// services/api/src/api/parties/list.py): the JSON shape GET /parties/list answers with, copied type-only for the web
// by parties.web.01.

import type { LedgerStats, PartyRole, RegisterPeriod } from "./register";
import type { SuggestionReason } from "./suggest";

export type CounterpartStatus =
  | "confirmed"
  | "suggested"
  | "read"
  | "tentative";

export interface CounterpartRow {
  /** The party id, or `alias:<key>` for a counterpart that is only a reading so far. */
  id: string;
  partyId: string | null;
  name: string;
  what: string | null;
  kind: string;
  rail: string | null;
  country: string | null;
  logoDomain: string | null;
  status: CounterpartStatus;
  roles: PartyRole[];
  defaultRoles: PartyRole[];
  orgNumber: string | null;
  account: string | null;
  accountName: string | null;
  count: number;
  inSek: number;
  outSek: number;
  lastSeen: string | null;
  aliasKeys: string[];
  statsSource: "bank" | "ledger" | "none";
  /** Why a suggestion is here: the ledger's own reasons (org number in a document, vouchers, rhythm). */
  reason: SuggestionReason | null;
  rhythm: LedgerStats["rhythm"] | null;
  /** The rung that named a reading (document, directory, ledger, anchor, model), so the row can say so. */
  source: string | null;
}

export interface CounterpartList {
  rows: CounterpartRow[];
  counts: {
    total: number;
    confirmed: number;
    suggested: number;
    read: number;
    tentative: number;
    unnamedTransactions: number;
  };
  period: RegisterPeriod;
  scbConfigured: boolean;
}
