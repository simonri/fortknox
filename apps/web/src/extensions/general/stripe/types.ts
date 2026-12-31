// The web's copy of Accounted's src/extensions/general/stripe/types.ts (webshops.web.01): what the settings panel reads. The
// server's half (stored rows, provider payloads) is services/api/src/api/stripe_payments/types.py.

/**
 * How far back an explicit backfill (POST /backfill) may reach. Our own floor,
 * same as Zettle's: far enough to cover the years anyone still books, short
 * enough that a mistyped year cannot ask for an unbounded scan (the balance
 * transaction list has no history limit of its own). The company lock date
 * still floors the window inside the sync. Lives here so the client panel
 * can bound its date picker without importing the server-side sync module.
 */
export const MAX_BACKFILL_YEARS = 3;

/** Status payload returned by GET /api/extensions/ext/stripe/status. */
export interface StripeStatusResponse {
  configured: boolean;
  connection: {
    id: string;
    status: "pending" | "active" | "revoked" | "error";
    stripe_account_id: string | null;
    livemode: boolean;
    display_name: string | null;
    error_message: string | null;
    connected_at: string | null;
    last_event_created_at: string | null;
    transaction_sync_enabled: boolean;
    last_balance_txn_synced_at: string | null;
  } | null;
}
