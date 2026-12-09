import type { QueryClient } from "@tanstack/react-query";
import type { DashboardContext } from "@/lib/dashboard/context";
import { dashboardContextQuery } from "@/lib/dashboard/query";
import { apiFetch } from "@/lib/extensions/api-fetch";

/** What AccountSettingsContent's mount effect read about the signed-in user. */
export interface OwnAccountProfile {
  /** `auth.getUser()`'s `user.email`. */
  email: string | null;
  /** `auth.getUser()`'s `user.new_email`: the address of a change still awaiting confirmation. */
  new_email: string | null;
  /** `profiles.full_name` of the user's own row. */
  full_name: string | null;
}

/**
 * The reads AccountSettingsContent (tenancy.web.06) made with the browser Supabase client on mount: `auth.getUser()`
 * for the email and the pending new email, then `.from('profiles').select('full_name').eq('id', user.id)`. Resolves
 * null where `getUser()` gave no user (the component then only clears its loading flag).
 *
 * Fortknox: the email and the pending address are GET /auth/me's `data.email` and `data.new_email` (Accounted's
 * route, auth.api.04). profiles.full_name is GET /dashboard/context's `user.fullName` (api.web_shell.dashboard reads it
 * for every shell), fetched through the `_app` layout's query so it shares that cache entry, which router.refresh()
 * invalidates after a save; a failed read gives null, as the profiles read's `data` did.
 */
export async function fetchOwnAccountProfile(
  queryClient: QueryClient,
): Promise<OwnAccountProfile | null> {
  // getUser() resolved `{ user: null }` on a failed session read instead of throwing; a network failure here does too.
  const res = await apiFetch("/auth/me").catch(() => null);
  if (!res?.ok) return null;
  const body = (await res.json().catch(() => null)) as {
    data?: { email?: string | null; new_email?: string | null };
  } | null;
  const me = body?.data;
  if (!me) return null;
  const context = (await queryClient
    .fetchQuery(dashboardContextQuery())
    .catch(() => null)) as DashboardContext | null;
  return {
    email: me.email ?? null,
    new_email: me.new_email ?? null,
    full_name: context?.user?.fullName ?? null,
  };
}
