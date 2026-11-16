/**
 * Accounted's src/components/auth/BrowserSessionGuard.tsx, replaced (auth.web.02; DECISIONS 2026-11-16).
 *
 * Accounted's guard caught a split it alone could have: the server rendered the dashboard for an authenticated
 * user while the browser's own Supabase client held no session (a duplicate sb-* cookie the two parsed differently),
 * so every direct browser read ran as anon and RLS returned empty lists. It then offered a sign-in that scrubbed
 * every cookie variant (lib/auth/browser-session-cookies.ts, replaced for the same reason).
 *
 * In Fortknox one Auth0 SPA session decides both whether the dashboard renders and which bearer token every API
 * request carries, and it lives in the SDK's storage, not in document.cookie. There is no second session to fall
 * out of step with, and a token the SDK can no longer refresh already ends the session (providers/auth.tsx). The
 * dashboard shell keeps mounting this name, so it stays as a component that renders nothing.
 */
export function BrowserSessionGuard() {
  return null;
}
