import { useQuery } from "@tanstack/react-query";
import type { DashboardContext } from "@/lib/dashboard/context";
import { dashboardContextQuery } from "@/lib/dashboard/query";
import type { UserUiState } from "@/lib/ui-state/client";

/**
 * Accounted's src/lib/hooks/use-ui-state.ts (web_shell.web.03).
 *
 * Client-side read of user_preferences.ui_state (nav folds, split-button
 * last-used modes). Pages use this to seed SplitButton's initial mode; writes
 * go through lib/ui-state/client (POST /user/ui-state).
 *
 * Accounted selected the row through Supabase under RLS. Fortknox reads it from
 * GET /dashboard/context, which already carries the caller's ui_state for the
 * shell: the hook shares the dashboard layout's cache entry and never refetches
 * it on its own (staleTime Infinity on this observer), as the SWR read revalidated
 * at most once a minute and never on focus.
 *
 * Errors degrade to an empty state: the UI falls back to its defaults.
 */
export function useUiState(): {
  uiState: UserUiState | undefined;
  loaded: boolean;
} {
  const { data, isError } = useQuery({
    ...dashboardContextQuery(),
    staleTime: Number.POSITIVE_INFINITY,
    select: (body) =>
      ((body as DashboardContext).uiState as UserUiState | null) ?? {},
  });
  const uiState = isError ? {} : data;
  return { uiState, loaded: uiState !== undefined };
}
