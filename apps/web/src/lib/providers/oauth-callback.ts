/**
 * The browser hop of the provider migration's OAuth callback (Accounted's GET
 * /api/extensions/ext/arcim-migration/callback). The provider redirects the popup to the web app's
 * /extensions/ext/arcim-migration/callback, which carries no bearer, so this page calls the API route of the same
 * path with the bearer and `Accept: application/json`. The API answers `{redirect}` where the route sent a 302 (the
 * hand-off to the origin the connection started on) and `{outcome}` where it rendered the popup page; the page then
 * does what that page's script did (api.migration_providers.connect_routes `_Outcome`).
 */

import { apiUrl } from "@/lib/api-base-url";
import { bearerHeaders } from "@/lib/auth/auth-callback";

export interface ProviderOAuthOutcome {
  title: string;
  note: string;
  message: string | null;
  /** What the opener listens for: `arcim-oauth-success` or `arcim-oauth-error`. */
  post: Record<string, unknown>;
  targetOrigin: string;
  /** Where a tab without an opener goes instead. */
  fallbackUrl: string;
  close: boolean;
}

export interface FinishProviderCallbackDeps {
  /** The signed-in session's token getter; null when signed out (the API then refuses the initiator check). */
  getAccessToken: (() => Promise<string | undefined>) | null;
  fetch?: typeof fetch;
  navigate?: (url: string) => void;
  opener?: () => Window | null;
  close?: () => void;
  origin?: string;
}

/** The outcome when the API gave none: the route's own failure page. */
function failedHop(origin: string): ProviderOAuthOutcome {
  const reason = "Anslutningen kunde inte slutföras. Försök igen.";
  return {
    title: "Anslutningen misslyckades",
    note: "Du kan stänga det här fönstret.",
    message: reason,
    post: { type: "arcim-oauth-error", reason, cancelled: false },
    targetOrigin: origin,
    fallbackUrl: `${origin}/import?${new URLSearchParams({ migration: "error", reason })}`,
    close: false,
  };
}

/**
 * Runs the callback for the page's query string (`window.location.search`, with its leading `?`). Answers the outcome
 * for the page to show, or null when the tab is navigating away.
 */
export async function finishProviderCallback(
  search: string,
  deps: FinishProviderCallbackDeps,
): Promise<ProviderOAuthOutcome | null> {
  const doFetch = deps.fetch ?? fetch;
  const navigate =
    deps.navigate ?? ((target: string) => window.location.replace(target));
  let outcome: ProviderOAuthOutcome;
  try {
    const res = await doFetch(
      apiUrl(`/extensions/ext/arcim-migration/callback${search}`),
      {
        headers: {
          Accept: "application/json",
          ...(await bearerHeaders(deps.getAccessToken)),
        },
        cache: "no-store",
      },
    );
    if (!res.ok) throw new Error(`provider callback failed: ${res.status}`);
    const answer = (await res.json()) as {
      redirect?: string;
      outcome?: ProviderOAuthOutcome;
    };
    if (answer.redirect) {
      navigate(answer.redirect);
      return null;
    }
    if (!answer.outcome) {
      throw new Error("provider callback answered without an outcome");
    }
    outcome = answer.outcome;
  } catch (error) {
    console.error("[arcim-migration] callback hop failed", error);
    outcome = failedHop(deps.origin ?? window.location.origin);
  }

  const opener = (deps.opener ?? (() => window.opener as Window | null))();
  if (!opener) {
    navigate(outcome.fallbackUrl);
    return null;
  }
  opener.postMessage(outcome.post, outcome.targetOrigin);
  // A failed outcome stays open: its message is dropped when the opener is on another origin, and closing anyway
  // would turn that into an invisible failure.
  if (outcome.close) (deps.close ?? (() => window.close()))();
  return outcome;
}
