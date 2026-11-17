/**
 * Owner-type stub (RULINGS 1) of Accounted's src/lib/reconciliation/schemas.ts (reconciliation.api.03): only
 * ReconciliationAccount, the GET /reconciliation/accounts row the Konton page (components/accounts/AccountsOverview,
 * ledger.web.01) lists. Accounted inferred it from ReconciliationAccountSchema (zod); this spells the inferred shape
 * out until reconciliation ports the schemas here.
 */

export type ReconciliationAccount = {
  /** 'bank:<cash_account_id>' | 'skattekonto' | 'manual:<account_number>' (AccountKeySchema). */
  account_key: string;
  kind: "bank" | "skattekonto" | "manual";
  account_number: string;
  name: string;
  currency: string;
  logo_url: string | null;
  source: {
    type:
      | "psd2"
      | "bank_file"
      | "skatteverket_api"
      | "skatteverket_file"
      | "manual";
    /** ISO timestamp of the last successful sync / import; null when never. */
    synced_at: string | null;
    /** True when the outside truth is older than STALE_AFTER_DAYS. */
    stale: boolean;
  };
  status: {
    state: "reconciled" | "open" | "stale" | "not_configured";
    /** ISO timestamp the status was computed for (snapshot time or now). */
    as_of: string;
    unexplained_difference: number | null;
    open_counts: {
      proposed: number;
      unmatched_external: number;
      unmatched_ledger: number;
    };
  } | null;
  /** Another enabled cash account shares this IBAN and currency (reconnect duplicate). */
  superseded_by: string | null;
  /** through_date of the latest active sign-off, null when the account was never signed off. */
  signed_off_through?: string | null;
};
