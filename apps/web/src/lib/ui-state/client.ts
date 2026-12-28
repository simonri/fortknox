/**
 * Port of Accounted's src/lib/ui-state/client.ts.
 *
 * Fortknox: Accounted posted to its own origin's /api/user/ui-state with the session cookie. The API lives on its own
 * origin here and authenticates with the Auth0 bearer token, so the POST goes through the generated API client (whose
 * request interceptor adds the token) to POST /user/ui-state.
 */
import { client } from "@/lib/client";

export type AgentPanelMode = "docked" | "floating";

/** Viewport pixels of the undocked assistant window. */
export interface AgentPanelFloatRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface AgentPanelState {
  mode?: AgentPanelMode;
  dock_width?: number;
  float?: AgentPanelFloatRect;
}

/**
 * Shape of user_preferences.ui_state (Accounted's UserUiState in src/types; the API's
 * api.common.shared_types.UserUiState). All fields optional: the bag grows as UI surfaces add preferences.
 */
export interface UserUiState {
  /** Split-button last-used create modes, keyed per surface, e.g. create_mode.bookkeeping = 'mall'. */
  create_mode?: Record<string, string>;
  /** Assistant panel geometry: docked width, undocked floating rect, and which of the two modes is active. */
  agent_panel?: AgentPanelState;
  /** One-time expired-trial dialog acknowledgement, keyed per company (companyId -> ISO timestamp of the ack). */
  trial_expired_ack?: Record<string, string>;
  /** Transaktioner column visibility. */
  tx_columns?: { hidden?: string[] };
  /**
   * Favoriter: the hrefs of the menu rows this person pinned, in the order they were added. Per person, not per
   * company: the sidebar draws only the ones the open company's menu shows.
   */
  nav_favorites?: string[];
  /**
   * Row density of the verifikat list (components/bookkeeping/JournalEntryList). Per person, for every company and
   * device: a sign-out empties the browser's storage, so it is kept here.
   */
  journal_density?: "compact" | "comfortable";
  /** Hem's first-thing block closed by this user, keyed per company (companyId -> ISO timestamp of the close). */
  first_thing_closed?: Record<string, string>;
  /** When this user last went through Hem's question walk, keyed per company (companyId -> ISO timestamp). */
  hem_questions_passed?: Record<string, string>;
}

export const UI_STATE_ENDPOINT = "/user/ui-state";

/**
 * Fire-and-forget persistence of a partial user_preferences.ui_state patch
 * (nav collapse/folds, split-button last-used modes). Cosmetic preference
 * data: a lost write self-corrects on the next change, so failures are
 * swallowed deliberately.
 */
export function persistUiState(patch: Partial<UserUiState>): void {
  void Promise.resolve()
    .then(() =>
      client.post({
        url: UI_STATE_ENDPOINT,
        headers: { "Content-Type": "application/json" },
        body: patch,
      }),
    )
    .catch(() => {});
}

/**
 * Stores a ui_state patch and hands back the response, for a preference whose
 * refused save is shown and put back instead of swallowed (the favourite menu
 * rows, components/dashboard/use-nav-favorites.ts). A network failure reaches
 * the caller.
 */
export async function saveUiState(
  patch: Partial<UserUiState>,
): Promise<Response> {
  const { response, error } = await client.post({
    url: UI_STATE_ENDPOINT,
    headers: { "Content-Type": "application/json" },
    body: patch,
  });
  if (!response) throw error;
  return response;
}

/**
 * Remember the last-used mode of a split button (ui_state.create_mode),
 * keyed per surface (e.g. 'bookkeeping' -> 'mall').
 */
export function rememberCreateMode(surface: string, mode: string): void {
  persistUiState({ create_mode: { [surface]: mode } });
}

/**
 * Resolve which split-button mode to show as primary on first render:
 * the persisted last-used mode when it's still one of the valid options,
 * otherwise the given fallback. Guards against stale persisted keys after
 * an option is renamed or removed.
 */
export function resolveInitialMode<T extends string>(
  uiState: UserUiState | undefined | null,
  surface: string,
  validKeys: readonly T[],
  fallback: T,
): T {
  const persisted = uiState?.create_mode?.[surface];
  if (persisted && (validKeys as readonly string[]).includes(persisted)) {
    return persisted as T;
  }
  return fallback;
}
