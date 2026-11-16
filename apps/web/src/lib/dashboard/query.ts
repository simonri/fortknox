import { dashboardContextOptions } from "@fortknox/client";
import { client } from "@/lib/client";
import { hasPendingInviteCookie } from "./context";

/**
 * The GET /dashboard/context query, as the `_app` layout route reads it. Every reader builds it here, so a hook that
 * reads one of its values (useUiState) shares the layout's cache entry instead of fetching the context again.
 */
export function dashboardContextQuery() {
  return dashboardContextOptions({
    client,
    query: {
      pending_invite: hasPendingInviteCookie(),
      host: typeof window !== "undefined" ? window.location.host : undefined,
    },
  });
}
