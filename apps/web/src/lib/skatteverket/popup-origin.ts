/**
 * Origins the Skatteverket OAuth popup may post back from (port of Accounted's src/lib/skatteverket/popup-origin.ts).
 *
 * The provider redirects to the host pinned by FORTKNOX_SKV_OAUTH_BASE_URL (the redirect_uri registered with
 * Skatteverket in Utvecklarportalen). That host only forwards the browser to the origin the flow started on, and the
 * success/error page posts from there: the opener's own origin. The pinned host stays accepted for flows in flight
 * across a deploy.
 *
 * Origin alone is never sufficient: callers must also verify that event.source is the popup window they themselves
 * opened.
 */
export function isAllowedSkvPopupOrigin(
  eventOrigin: string,
  windowOrigin: string,
): boolean {
  if (eventOrigin === windowOrigin) return true;
  const base = import.meta.env.FORTKNOX_SKV_OAUTH_BASE_URL;
  if (!base) return false;
  try {
    return eventOrigin === new URL(base).origin;
  } catch {
    return false;
  }
}

/** isAllowedSkvPopupOrigin against this window, the check useOAuthPopup takes. */
export function isSkvPopupOrigin(origin: string): boolean {
  return isAllowedSkvPopupOrigin(origin, window.location.origin);
}

/** What the Skatteverket callback page posts back to its opener. */
export type SkvPopupMessage = { type?: string; reason?: unknown };
