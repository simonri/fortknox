// The shapes GET /bolaget/share-register answers for the register and its entries (Accounted's src/lib/bolaget/view.ts; built by services/api's api/corporate/view.py).

import type { ShareClass, ShareEventKind } from "./types";

export interface ShareRegisterHolderView {
  party_id: string;
  name: string;
  kind: "person" | "company";
  /** Masked personnummer (XXXXXXXX-1234), org number or masked foreign identity number; null when missing. */
  identity: string | null;
  has_address: boolean;
  shares: number;
  votes: number;
  capital_pct: number;
  votes_pct: number;
  by_class: Array<{ share_class_id: string; code: string; shares: number }>;
  ranges: Array<{
    range_start: number;
    range_end: number;
    share_class_id: string;
  }>;
  /** Board member, suppleant or VD on as_of (ABL 8:45). */
  officer: boolean;
}

export interface ShareRegisterView {
  as_of: string;
  is_avstamningsbolag: boolean;
  /**
   * When every share had been entered and the register was taken into use;
   * null while it is set up. In use, an entry carries the day it is made and
   * no ingaende entry is taken.
   */
  setup_completed_at: string | null;
  total_shares: number;
  total_votes: number;
  next_free_share_number: number;
  classes: Array<
    Omit<ShareClass, "id"> & {
      share_class_id: string;
      shares: number;
      votes: number;
    }
  >;
  holders: ShareRegisterHolderView[];
  notes: Array<{
    kind: "aktiebrev" | "pant" | "nyttjanderatt";
    range_start: number;
    range_end: number;
    aktiebrev_number: string | null;
    counterparty_party_id: string | null;
    counterparty_name: string | null;
    event_number: number;
    event_date: string;
  }>;
  reconciliation: {
    status:
      | "match"
      | "mismatch"
      | "settings_empty"
      | "register_empty"
      | "both_empty";
    register_shares: number;
    settings_shares: number | null;
    aktiekapital: number | null;
    /** aktiekapital / antal aktier, when both are known (never stored). */
    kvotvarde: number | null;
  };
  /** Holders a person must still complete for the printout (ABL 5:5). */
  incomplete: { without_identity: number; without_address: number };
  /**
   * Stored note entries (aktiebrev, pant, nyttjanderätt) the history cannot
   * hold. They are left out of `notes`; each is voided with a rättelse.
   */
  note_problems: Array<{
    share_register_event_id: string;
    event_number: number;
    event_date: string;
    kind: "aktiebrev" | "pant" | "nyttjanderatt";
    message: string;
  }>;
  events_count: number;
  /** The number of the newest entry (0 when there is none): send it as expected_last_event_number with a new entry. */
  last_event_number: number;
}

export interface ShareEventView {
  share_register_event_id: string;
  event_number: number;
  /** The day the entry belongs to in the register. */
  event_date: string;
  /** The day of the event when it is earlier than event_date; else null. */
  occurred_on: string | null;
  entered_at: string;
  kind: ShareEventKind;
  kind_label: string;
  text: string;
  voided: boolean;
  corrects_event_id: string | null;
  share_class_id: string | null;
  from_party_id: string | null;
  to_party_id: string | null;
  counterparty_party_id: string | null;
  range_start: number | null;
  range_end: number | null;
  transfer_reason: string | null;
  price_total: number | null;
  ratio: number | null;
  aktiebrev_number: string | null;
  aktiebrev_action: "issued" | "returned" | null;
  note_status: "open" | "closed" | null;
  registered_on: string | null;
  decision_id: string | null;
  document_id: string | null;
  journal_entry_id: string | null;
  note: string | null;
}
