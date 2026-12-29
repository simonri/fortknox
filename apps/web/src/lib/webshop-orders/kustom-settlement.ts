/**
 * The payout POST /webshop-orders/kustom-settlement answers with: the type of Accounted's
 * src/lib/webshop-orders/kustom-settlement.ts, whose report parser is the API's (webshops.api.07).
 */

export interface KustomPayout {
  reference: string | null;
  merchantId: string;
  /** YYYY-MM-DD, or null when the report leaves it out. */
  payoutDate: string | null;
  currency: string;
  sales: number;
  returns: number;
  /** Reversed (disputed) purchases: not on the Orders page, booked by hand. */
  reversals: number;
  /** Kustom's fees excluding VAT (total_fee_amount). */
  fees: number;
  /** The VAT Kustom charges on its fees (total_tax_amount). */
  feeVat: number;
  /** Held back from this payout: still owed by Kustom, not a cost. */
  holdback: number;
  /** Released from earlier holdbacks. */
  release: number;
  /** Everything else the payout nets in: corrections, charges, credits, debt. */
  other: number;
  /** What Kustom pays out (total_settlement_amount). */
  settlement: number;
}
