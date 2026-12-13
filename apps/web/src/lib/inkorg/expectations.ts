/**
 * The wire shapes of Accounted's src/lib/inkorg/expectations.ts (documents.api.06), the answer of GET
 * /inkorg/expectations, for the Inkorg's browser components. The finding itself runs on the server
 * (services/api/src/api/documents/expectations.py); the route has no response model, so the client has no type.
 */
import type { IntakeSourceId } from "@/lib/intake/sources";

export type Cadence = "monthly" | "quarterly" | "yearly";

export interface AmountRange {
  /** Median of the latest few, so a price change shows within a few bills. */
  usual: number;
  min: number;
  max: number;
}

export type ExpectedDoor = IntakeSourceId | "portal";

/** The doors that deliver by themselves: nobody has to fetch, forward or upload anything. */
export const ON_THE_WAY_DOORS = ["peppol", "intake_email"] as const;
export type OnTheWayDoor = (typeof ON_THE_WAY_DOORS)[number];

/** One expected document, as GET /api/inkorg/expectations answers it. */
export interface Expectation {
  key: string;
  counterparty: string;
  supplier_id: string | null;
  cadence: Cadence;
  /** YYYY-MM-DD, and the window either side of it. */
  expected_on: string;
  window_from: string;
  window_to: string;
  /** Kronor. Null when no amount in SEK is known. */
  amount: AmountRange | null;
  door: ExpectedDoor | null;
  portal: { vendor: string; url: string } | null;
  last_seen: string;
  /** Distinct billing dates the cadence was read from. */
  occurrences: number;
  /** The vendor's own icon from our logos bucket (lib/vendor-logos), when one is stored. */
  logo_url?: string | null;
}

/** A purchase under Saknar underlag whose document is on its way. */
export interface PurchaseOnTheWay {
  transaction_id: string;
  expectation_key: string;
  counterparty: string;
  door: OnTheWayDoor;
  /** The last day it is still on its way; after it the purchase needs a person again. */
  expected_by: string;
}

export interface ExpectationsResponse {
  horizon_days: number;
  expectations: Expectation[];
  on_the_way: PurchaseOnTheWay[];
}
