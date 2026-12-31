// The web's copy of Accounted's src/extensions/general/shopify/types.ts (webshops.web.01): what the settings panel reads. The
// server's half (stored rows, provider payloads) is services/api/src/api/shopify/types.py.

/**
 * How far back an explicit backfill (POST /backfill) may reach. Our own floor,
 * same as Zettle's: far enough to cover the years anyone still books, short
 * enough that a mistyped year cannot ask for an unbounded scan. Note that
 * Shopify itself only returns orders older than 60 days to apps holding the
 * read_all_orders scope; a backfill past that on a read_orders-only app comes
 * back empty, not as an error. Lives here so the client panel can bound its
 * date picker without importing the server-side sync module.
 */
export const MAX_BACKFILL_YEARS = 3;

/** Status payload returned by GET /api/extensions/ext/shopify/status. */
export interface ShopifyStatusResponse {
  configured: boolean;
  connection: {
    id: string;
    status: "pending" | "active" | "revoked" | "error";
    shop_domain: string;
    shop_name: string | null;
    currency: string | null;
    error_message: string | null;
    connected_at: string | null;
    transaction_sync_enabled: boolean;
    last_order_synced_at: string | null;
  } | null;
}
