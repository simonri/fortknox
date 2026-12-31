// The web's copy of Accounted's src/extensions/general/woocommerce/types.ts (webshops.web.01): what the settings panel reads. The
// server's half (stored rows, provider payloads) is services/api/src/api/woocommerce/types.py.

/**
 * How far back an explicit backfill (POST /backfill) may reach. Our own floor,
 * same as Zettle's: far enough to cover the years anyone still books, short
 * enough that a mistyped year cannot ask for an unbounded scan (wc/v3 has no
 * history limit of its own). Lives here so the client panel can bound its
 * date picker without importing the server-side sync module.
 */
export const MAX_BACKFILL_YEARS = 3;

/**
 * How many trailing characters of the consumer key the store's admin shows:
 * WooCommerce stores truncated_key = substr($consumer_key, -7) when it mints
 * a key and lists it under REST API keys as "Consumer key ending in". Typing
 * them proves control of the store after the wc-auth handshake
 * (POST /verify-store). Lives here so the client panel can name the count.
 */
export const KEY_SUFFIX_LENGTH = 7;

/** Connection fields safe for the browser (never encrypted credentials). */
export interface WooCommerceConnectionStatus {
  id: string;
  status: "pending" | "active" | "revoked" | "error";
  store_url: string;
  store_name: string | null;
  currency: string | null;
  error_message: string | null;
  connected_at: string | null;
  transaction_sync_enabled: boolean;
  last_order_synced_at: string | null;
}

/**
 * An order the sync skipped because its currency could not be resolved,
 * kept until a later sync imports it (lib/skipped-orders).
 */
export interface SkippedCurrencyOrder {
  /** wc/v3 order id. */
  order_id: number;
  /** Display order number (plugins can renumber). */
  order_number: string;
  /** Order creation date (YYYY-MM-DD, UTC), null when the store sent none. */
  order_date: string | null;
  /** The currency value exactly as the store sent it, truncated. */
  currency: string;
  first_seen_at: string;
  last_seen_at: string;
}

/** The skipped list as GET /status hands it to the panel. */
export interface SkippedOrdersStatus {
  /** Exact number of skipped orders still missing. */
  count: number;
  /** The oldest of them, bounded (SKIPPED_ORDERS_STATUS_LIMIT). */
  orders: SkippedCurrencyOrder[];
}

/** A connection as GET /status returns it. */
export type WooCommerceConnectionStatusView = WooCommerceConnectionStatus & {
  /** Present only while the store has orders that never imported. */
  skipped_currency_orders?: SkippedOrdersStatus;
};

/** Status payload returned by GET /api/extensions/ext/woocommerce/status. */
export interface WooCommerceStatusResponse {
  configured: boolean;
  /** First entry of `connections`; kept for the old single-store shape. */
  connection: WooCommerceConnectionStatusView | null;
  /** Multi-store: every active connection (or the latest inactive row). */
  connections: WooCommerceConnectionStatusView[];
}
