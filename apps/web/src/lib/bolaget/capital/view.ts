// The shapes GET /bolaget/capital* answers, as far as the page reads them (Accounted's CapitalView, Ku31Status and LedgerPayout of src/lib/bolaget/capital/{view,ku31,dividends}.ts; built by services/api's api/corporate/capital).

import type { CAPITAL_CHANGE_KINDS } from "./types";

interface CapitalHolder {
  party_id: string;
  name: string;
  /** Masked personnummer or the org number; never the full personnummer. */
  identity: string | null;
  share_count: number;
  amount: number;
}

export interface CapitalView {
  dividends: Array<{
    dividend_id: string;
    decided_on: string;
    status: "decided" | "booked" | "paid" | "cancelled";
    amount_per_share: number | null;
    total_amount: number;
    record_date: string;
    payment_date: string;
    prudence_confirmed: boolean;
    holders: CapitalHolder[];
  }>;
  contributions: Array<{
    shareholder_contribution_id: string;
    kind: "contribution" | "repayment";
    name: string;
    promised_on: string;
    amount: number;
    conditional: boolean;
    status: string;
  }>;
  capital_changes: Array<{
    capital_change_id: string;
    kind: (typeof CAPITAL_CHANGE_KINDS)[number];
    decided_on: string;
    share_count: number;
    share_capital_amount: number;
    registered_on: string | null;
    payment_entry_id: string | null;
    status: "decided" | "registered" | "cancelled";
  }>;
}

export interface Ku31Status {
  deadline: string;
  /** Dividends with a betalningsdag in the year that are still only decided (not booked): not in the file. */
  unbooked_dividends: number;
  recipients: Array<{
    party_id: string;
    name: string;
    identity: string | null;
    /** The year's dividends to this holder, to the öre. */
    amount: number;
    /** What field 574 reports: whole kronor, öre dropped. */
    reported_amount: number;
    reported: boolean;
    /** Why a holder is not in the file. */
    reason: "legal_person" | "personnummer_missing" | null;
  }>;
  famansforetag: boolean | null;
  famansforetag_derivation: { derived: boolean; top_four_votes_pct: number };
  contact: { name: string | null; phone: string | null; email: string | null };
  blockers: Array<{ code: string; message_sv: string; party_id?: string }>;
  ready: boolean;
}

export interface LedgerPayout {
  journal_entry_id: string;
  voucher: string;
  entry_date: string;
  amount: number;
}
