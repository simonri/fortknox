/**
 * Emailed auth links spend their one-time token on a click, never on a fetch (port of src/lib/auth/confirm-link.ts,
 * ported early by auth.delta.01).
 *
 * Mail scanners and link checkers open the links in an email before the user does: on delivery, and again at the
 * moment of the click. A link that spent its token on arrival was used up by the first of those fetches, and the
 * user's own click then failed as an expired link. So the /auth/callback page only holds an emailed token_hash and
 * sends the browser to /auth/confirm, whose button is the one place the token is spent (forwarded to the identity
 * provider's ticket page, or posted to the API for its own email-change tokens).
 *
 * The token never travels in the confirm page's URL: a page URL is recorded by analytics pageviews and session
 * replay and kept in browser history, and an unspent token_hash is a sign-in. Accounted held it in an HttpOnly cookie
 * scoped to the callback; a page script cannot write HttpOnly cookies, so the SPA holds it in this tab's
 * sessionStorage, which no request carries and which the link's own tab keeps across the redirect.
 */

export const CONFIRM_LINK_STORAGE_KEY = "accounted-confirm-link";

/** The one reader of the held token: the callback, which the confirm click continues. */
export const CONFIRM_LINK_CALLBACK_PATH = "/auth/callback";

/** Far longer than landing on the confirm page and clicking takes, and short enough that an unused token does not linger. */
export const CONFIRM_LINK_MAX_AGE_SECONDS = 60 * 60;

/**
 * The confirm page's query: the link's own query (type, next, flow, ...) so the click continues with the parameters
 * the emailed link carried. Never the token itself.
 */
export function confirmPageQuery(query: URLSearchParams): URLSearchParams {
  const params = new URLSearchParams(query);
  params.delete("token_hash");
  return params;
}

/** Where the confirm click continues: the callback, with the link query and never the token (confirmFormAction). */
export function confirmFormAction(query: URLSearchParams): string {
  const search = confirmPageQuery(query).toString();
  return search
    ? `${CONFIRM_LINK_CALLBACK_PATH}?${search}`
    : CONFIRM_LINK_CALLBACK_PATH;
}

interface HeldToken {
  token: string;
  expiresAt: number;
}

function storage(): Storage | null {
  try {
    return typeof window === "undefined" ? null : window.sessionStorage;
  } catch {
    return null;
  }
}

/** Hold an emailed link's token for the confirm click. */
export function holdConfirmLinkToken(
  token: string,
  now: number = Date.now(),
  store: Storage | null = storage(),
): void {
  if (!store) return;
  const held: HeldToken = {
    token,
    expiresAt: now + CONFIRM_LINK_MAX_AGE_SECONDS * 1000,
  };
  try {
    store.setItem(CONFIRM_LINK_STORAGE_KEY, JSON.stringify(held));
  } catch {
    // Storage refused: the click finds no held token and answers the dead-link notice.
  }
}

/**
 * The held token for the confirm click, cleared whatever the outcome so a second click never retries a spent one.
 * Null when it is gone: another browser or tab, more than an hour later, or the back button after it was spent.
 */
export function takeConfirmLinkToken(
  now: number = Date.now(),
  store: Storage | null = storage(),
): string | null {
  if (!store) return null;
  let raw: string | null = null;
  try {
    raw = store.getItem(CONFIRM_LINK_STORAGE_KEY);
    store.removeItem(CONFIRM_LINK_STORAGE_KEY);
  } catch {
    return null;
  }
  if (!raw) return null;
  try {
    const held = JSON.parse(raw) as Partial<HeldToken>;
    if (typeof held.token !== "string" || !held.token) return null;
    if (typeof held.expiresAt !== "number" || held.expiresAt <= now)
      return null;
    return held.token;
  } catch {
    return null;
  }
}
