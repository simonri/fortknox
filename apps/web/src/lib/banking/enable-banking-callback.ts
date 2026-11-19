/**
 * The browser hop of the Enable Banking PSD2 callback (Accounted's GET /api/extensions/enable-banking/callback,
 * src/app/api/extensions/enable-banking/callback/route.ts). The bank redirects the browser to the web app's
 * /extensions/enable-banking/callback, which carries no bearer, so this page calls the API route of the same path
 * with the bearer and `Accept: application/json`. The API answers `{redirect}` for every 307 the route sent and,
 * once the finalize work is done, for the URL the streamed finalize page sent the tab to (DECISIONS banking gate).
 *
 * The hand-off mirrors finalize-page.ts renderFinalizeRedirect: opened as a popup (the onboarding journey), the URL
 * goes to the opener and the popup closes; otherwise the tab navigates.
 */

import { apiUrl } from "@/lib/api-base-url";
import { bearerHeaders } from "@/lib/auth/auth-callback";

/** Where a hop whose API call failed lands: the finalize page's own escape hatch ("gå till bankinställningarna"). */
export const BANK_CALLBACK_FALLBACK = "/settings/banking";

export interface FinishBankCallbackDeps {
  /** The signed-in session's token getter; null when signed out (the API then answers the login bounce). */
  getAccessToken: (() => Promise<string | undefined>) | null;
  fetch?: typeof fetch;
  navigate?: (url: string) => void;
  opener?: () => Window | null;
  close?: () => void;
  origin?: string;
}

function handOff(url: string, deps: FinishBankCallbackDeps): void {
  const navigate =
    deps.navigate ?? ((target: string) => window.location.replace(target));
  try {
    const opener = (deps.opener ?? (() => window.opener as Window | null))();
    if (opener && !opener.closed) {
      opener.postMessage(
        { type: "enable-banking-connected", url },
        new URL(url, deps.origin ?? window.location.origin).origin,
      );
      (deps.close ?? (() => window.close()))();
      return;
    }
  } catch {
    // As the finalize page: a cross-origin opener that refuses falls through to navigating this tab.
  }
  navigate(url);
}

/** Runs the callback for the page's query string (`window.location.search`, with its leading `?`). */
export async function finishBankCallback(
  search: string,
  deps: FinishBankCallbackDeps,
): Promise<void> {
  const doFetch = deps.fetch ?? fetch;
  let target = BANK_CALLBACK_FALLBACK;
  try {
    const res = await doFetch(
      apiUrl(`/extensions/enable-banking/callback${search}`),
      {
        headers: {
          Accept: "application/json",
          ...(await bearerHeaders(deps.getAccessToken)),
        },
        cache: "no-store",
      },
    );
    if (!res.ok) throw new Error(`bank callback failed: ${res.status}`);
    const answer = (await res.json()) as { redirect?: unknown };
    if (typeof answer.redirect !== "string") {
      throw new Error("bank callback answered without a redirect");
    }
    target = answer.redirect;
  } catch (error) {
    console.error("[enable-banking] callback hop failed", error);
  }
  handOff(target, deps);
}
