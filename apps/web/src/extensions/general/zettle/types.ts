// The web's copy of Accounted's src/extensions/general/zettle/types.ts (webshops.web.01): what the settings panel reads. The
// server's half (stored rows, provider payloads) is services/api/src/api/zettle/types.py.

/**
 * How far back an explicit backfill (POST /backfill) may reach. Zettle's
 * Purchase API v2 documents no history limit, so this is our own floor: far
 * enough to cover the years anyone still books, short enough that a mistyped
 * year cannot ask for an unbounded scan. Lives here so the client panel can
 * bound its date picker without importing the server-side sync module.
 */
export const MAX_BACKFILL_YEARS = 3;

/** Status payload returned by GET /api/extensions/ext/zettle/status. */
export interface ZettleStatusResponse {
  configured: boolean;
  connection: {
    id: string;
    status: "pending" | "active" | "revoked" | "error";
    organization_uuid: string | null;
    organization_name: string | null;
    currency: string | null;
    error_message: string | null;
    connected_at: string | null;
    transaction_sync_enabled: boolean;
    last_order_synced_at: string | null;
  } | null;
}
