/**
 * The browser hop of the Stripe, Zettle and WooCommerce returns (Accounted's GET /api/extensions/stripe/callback,
 * /zettle/callback and /woocommerce/return). The partner redirects the browser to the web app, which carries no
 * bearer, so the page calls the API route of the same path with the bearer and `Accept: application/json` and
 * navigates to the `{redirect}` it answers (api.auth.oauth_browser_hop).
 */

import { apiUrl } from "@/lib/api-base-url";
import { bearerHeaders } from "@/lib/auth/auth-callback";

export type PartnerCallbackPath =
  | "/extensions/stripe/callback"
  | "/extensions/zettle/callback"
  | "/extensions/woocommerce/return";

/** Where a hop whose API call failed lands: the provider's own import page, where the connection is retried. */
export function partnerCallbackFallback(path: PartnerCallbackPath): string {
  return `/import?mode=${path.split("/")[2]}`;
}

export interface FinishPartnerCallbackDeps {
  /** The signed-in session's token getter; null when signed out (the API then answers the login bounce). */
  getAccessToken: (() => Promise<string | undefined>) | null;
  fetch?: typeof fetch;
  navigate?: (url: string) => void;
}

/** Runs the callback for the page's query string (`window.location.search`, with its leading `?`). */
export async function finishPartnerCallback(
  path: PartnerCallbackPath,
  search: string,
  deps: FinishPartnerCallbackDeps,
): Promise<void> {
  const navigate =
    deps.navigate ?? ((target: string) => window.location.replace(target));
  let target = partnerCallbackFallback(path);
  try {
    const res = await (deps.fetch ?? fetch)(apiUrl(`${path}${search}`), {
      headers: {
        Accept: "application/json",
        ...(await bearerHeaders(deps.getAccessToken)),
      },
      cache: "no-store",
    });
    if (!res.ok) throw new Error(`partner callback failed: ${res.status}`);
    const answer = (await res.json()) as { redirect?: unknown };
    if (typeof answer.redirect !== "string") {
      throw new Error("partner callback answered without a redirect");
    }
    target = answer.redirect;
  } catch (error) {
    console.error("[partner-callback] callback hop failed", error);
  }
  navigate(target);
}
