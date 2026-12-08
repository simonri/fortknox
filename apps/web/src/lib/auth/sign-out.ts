import { PortStub } from "@/lib/port-stub";

/**
 * Stub of the browser sign-out Accounted ran as `createClient().auth.signOut()` (src/lib/supabase/client.ts, Supabase
 * auth): end the current session, an anonymous sandbox session included, without leaving the page, and report a
 * failure as `{ error }` so the caller can stay put. The auth module replaces it (Auth0 session plus the sandbox's
 * anonymous session); ExtensionSandboxLockState and SandboxBanner then navigate to /register themselves.
 */
export async function signOut(): Promise<{ error: Error | null }> {
  throw new PortStub("src/lib/supabase/client.ts:createClient().auth.signOut");
}

/**
 * Stub of src/lib/auth/session-client.ts reloadTo: a full page load of `destination`, so nothing from the session
 * that ended stays in memory (ExtensionSandboxLockState after the sign-out). The auth module replaces it.
 */
export function reloadTo(_destination: string): void {
  throw new PortStub("src/lib/auth/session-client.ts:reloadTo");
}
