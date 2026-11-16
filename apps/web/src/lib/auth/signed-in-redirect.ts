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

function isAuthPagePath(path: string): boolean {
  const pathname = path.split(/[?#]/, 1)[0];
  return /^\/(login|register)(\/|$)/.test(pathname);
}
