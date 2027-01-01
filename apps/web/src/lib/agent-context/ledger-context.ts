// The types of Accounted's src/lib/agent-context/ledger-context.ts that the browser reads. The ledger context is built in the API:
// api.agent.context.ledger_context, behind GET /agent/knowledge.

export interface AccountUsage {
  account_number: string;
  account_name: string | null;
  postings_12m: number;
  last_used: string;
}

/**
 * Count-grounded evidence for a dominant pattern: "seen 47, agree 45" plus
 * recency. Agents over-trust bare printed ratios (they read 0.96 as safety,
 * not frequency), so the raw counts ride along and the digest description
 * frames this as historical frequency, never as "safe to auto-post".
 */
export interface PatternEvidence {
  seen_12m: number;
  agree: number;
  share: number;
  last_booked: string;
}

export interface CounterpartyPattern {
  counterparty: string;
  dominant: {
    /** Null for imported verifikat: the previous system had no categories. */
    category: string | null;
    account_number: string | null;
    vat_treatment: string | null;
  };
  evidence: PatternEvidence;
  /**
   * The basis: 'history' bank rows booked in Accounted, 'template' the same
   * with the learned template's account and VAT, 'imported_vouchers'
   * verifikat migrated from the previous system (evidence counts verifikat).
   */
  source: "history" | "template" | "imported_vouchers";
  /**
   * imported_vouchers only: how those verifikat settled. 'payable' or
   * 'receivable' means the history ran through leverantörs- or kundreskontra,
   * so a bank payment settles the open invoice instead of booking the account.
   */
  settled_via?: "bank" | "payable" | "receivable";
}

export interface SupplierPattern {
  supplier: string;
  dominant: {
    account_number: string;
    vat_treatment: string | null;
  };
  evidence: PatternEvidence;
  source: "supplier_invoices";
}

export interface ExplicitRule {
  rule_name: string;
  match: string;
  account_number: string | null;
  vat_treatment: string | null;
  source: "mapping_rule";
}

export interface LedgerContext {
  meta: {
    computed_at: string;
    window: { from: string; to: string };
    coverage: { posted_entries_window: number };
  };
  account_usage: AccountUsage[];
  counterparty_patterns: CounterpartyPattern[];
  supplier_patterns: SupplierPattern[];
  explicit_rules: ExplicitRule[];
  vat_profile: {
    registered: boolean;
    moms_period: string | null;
    treatments_used_12m: string[];
  };
  conventions: {
    accounting_method: string | null;
    voucher_series_in_use: string[];
    salary_run_active: boolean;
    typical_booking_lag_days: number | null;
  };
}
