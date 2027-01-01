// The types of Accounted's src/lib/agent-context/ledger-deep.ts that the browser reads. The entities are built in the API:
// api.agent.context.ledger_deep, behind GET /agent/knowledge.

export interface DeepEntity {
  /** Display label (the modal raw variant). */
  name: string;
  /** Identity key: normalized counterparty key, or supplier id. */
  key: string;
  /** Up to 8 distinct raw labels that merged into this entity. */
  variants: string[];
  /** True count of distinct raw labels merged. */
  variant_count: number;
  /** Number of bookings. */
  occurrences: number;
  /** Total paid, gross SEK (abs bank amount / invoice total). */
  total_amount: number;
  first_seen: string;
  last_seen: string;
  /** Median gap between distinct booking dates, days. null if < 2 dates. */
  cadence_days: number | null;
  dominant_account_number: string | null;
  /**
   * Laplace-smoothed consistency (cnt+1)/(total+2), 0..1: sample-size-honest,
   * so a single booking reads 0.67, never 1.0 (migration 20260710090000).
   */
  dominant_account_share: number | null;
  /** Raw evidence: bookings on the dominant account. */
  dominant_account_count: number | null;
  /** Raw evidence: all counted contra lines for the entity. */
  dominant_account_total: number | null;
  dominant_vat?: string | null;
  kind: "counterparty" | "supplier";
}

export interface DeepLedgerContext {
  counterparty_entities: DeepEntity[];
  supplier_entities: DeepEntity[];
}
