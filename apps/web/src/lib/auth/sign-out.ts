import { signOut as endSession } from "@/lib/auth/session-client";
import { browserRequestToken } from "@/lib/browser/api-auth";

/** Ends the identity SDK's session in this browser without leaving the page. */
export type LocalSessionEnder = () => Promise<void>;

let endLocalSession: LocalSessionEnder | null = null;

/** Registered by the auth provider (providers/auth) while it holds an Auth0 session; null otherwise. */
export function setLocalSessionEnder(next: LocalSessionEnder | null): void {
  endLocalSession = next;
}

/**
 * The browser sign-out Accounted ran as `createClient().auth.signOut()` (src/lib/supabase/client.ts): end the current
 * session without leaving the page, and report a failure as `{ error }` so the caller can stay put.
 * ExtensionSandboxLockState then navigates to /register itself, client-side, so the session must be gone from memory
 * too, or /register would send a still-signed-in visitor back into the app.
 *
 * Fortknox: the API revokes the session at the identity provider (POST /auth/logout through session-client's
 * signOut, which also clears the session-bound cookies and browser storage), then the Auth0 SDK forgets its session
 * without navigating. Fortknox has no anonymous sandbox session (DECISIONS 2026-12-06), so what ends is the caller's
 * own Auth0 session. Scope 'local': Accounted's caller was an anonymous user with one session, where Supabase's
 * default 'global' ended that same session; for a real account 'local' leaves the user's other devices alone.
 */
export async function signOut(): Promise<{ error: Error | null }> {
  const { error } = await endSession(browserRequestToken(), {
    scope: "local",
  });
  if (error) return { error: new Error(error.message) };
  try {
    await endLocalSession?.();
  } catch (cause) {
    return {
      error: cause instanceof Error ? cause : new Error(String(cause)),
    };
  }
  return { error: null };
}

/**
 * Stub of src/lib/auth/session-client.ts reloadTo: a full page load of `destination`, so nothing from the session
 * that ended stays in memory (ExtensionSandboxLockState after the sign-out). The auth module replaces it.
 */
export function reloadTo(_destination: string): void {
  throw new PortStub("src/lib/auth/session-client.ts:reloadTo");
}
