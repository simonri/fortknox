import type { QueryClient } from "@tanstack/react-query";
import type { DashboardContext } from "@/lib/dashboard/context";
import { dashboardContextQuery } from "@/lib/dashboard/query";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { markPortStub } from "@/lib/port-stub";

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
 * Fortknox: the email is GET /auth/me. profiles.full_name is GET /dashboard/context's `user.fullName`
 * (api.web_shell.dashboard reads it for every shell), fetched through the `_app` layout's query so it shares that
 * cache entry, which router.refresh() invalidates after a save; a failed read gives null, as the profiles read's
 * `data` did. The pending address (api.auth.email_change_request.pending_email_change) has no route yet: it is
 * auth's, and until auth exposes it (e.g. `new_email` on GET /auth/me) it resolves null, what getUser() handed back
 * with no change pending: the email row shows the plain help text. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export async function fetchOwnAccountProfile(
  queryClient: QueryClient,
): Promise<OwnAccountProfile | null> {
  // getUser() resolved `{ user: null }` on a failed session read instead of throwing; a network failure here does too.
  const res = await apiFetch("/auth/me").catch(() => null);
  if (!res?.ok) return null;
  const me = (await res.json().catch(() => null)) as {
    email?: string | null;
  } | null;
  if (!me) return null;
  markPortStub(
    "src/components/settings/sections/AccountSettingsContent.tsx:user.new_email read",
  );
  const context = (await queryClient
    .fetchQuery(dashboardContextQuery())
    .catch(() => null)) as DashboardContext | null;
  return {
    email: me.email ?? null,
    new_email: null,
    full_name: context?.user?.fullName ?? null,
  };
}
