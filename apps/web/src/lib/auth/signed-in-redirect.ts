/**
 * Where a signed-in visitor on /login or /register goes: the page side of Accounted's proxy
 * (src/lib/supabase/middleware.ts), which sent them to safeReturnTo(next, '/') because dropping the query "stranded
 * an already-signed-in user on the dashboard instead of the deep link they clicked".
 *
 * An explicit destination is a hard navigation, as Accounted's pages used for destinations that can be route
 * handlers (the MCP consent page). A `next` back to /login or /register would reload the same page forever in the
 * SPA (the proxy's redirect loop ended in the browser's "too many redirects"), so it counts as none.
 */
export function leaveAuthPageSignedIn(
  nextPath: string,
  goHome: () => void,
  assign: (url: string) => void = (url) => window.location.assign(url),
): void {
  if (nextPath === "/" || isAuthPagePath(nextPath)) {
    goHome();
    return;
  }
  assign(nextPath);
}

/**
 * Whether a signed-in visitor stays on /login instead of being sent on. A session-timeout re-login (`?reason=idle|
 * absolute`) waits for the timeout's own logout. A failed post-login step (`?error=auth_error`) keeps Accounted's
 * callback-error notice on screen: there a failed /auth/callback always meant no session, while here Auth0's session
 * exists before the API's step runs (the callback page also ends that session, lib/auth/auth-callback finishCallback).
 */
export function keepsSignedInVisitorOnLogin(query: {
  reason: string | null;
  error: string | null;
}): boolean {
  return (
    query.reason === "idle" ||
    query.reason === "absolute" ||
    query.error === "auth_error"
  );
}

function isAuthPagePath(path: string): boolean {
  const pathname = path.split(/[?#]/, 1)[0];
  return /^\/(login|register)(\/|$)/.test(pathname);
}
