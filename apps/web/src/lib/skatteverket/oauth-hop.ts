/**
 * The browser half of Skatteverket's BankID connect. Accounted's /authorize and /callback were same-origin routes that
 * read the session cookie; a navigation to Fortknox's API carries no bearer. So the web app serves pages at the same
 * paths (/extensions/ext/skatteverket/{authorize,callback}) that call the API route of the same path with the bearer
 * and `Accept: application/json` (api.skatteverket.oauth_hop): a redirect answers `{redirect}`, the callback's outcome
 * page answers its fields, and this module does what that page's script did.
 */
import { apiUrl } from "@/lib/api-base-url";
import { bearerHeaders } from "@/lib/auth/auth-callback";
import { getResponseErrorMessage } from "@/lib/errors/get-error-message";
import type { SkvPopupMessage } from "@/lib/skatteverket/popup-origin";

const AUTHORIZE_PATH = "/extensions/ext/skatteverket/authorize";
const CALLBACK_PATH = "/extensions/ext/skatteverket/callback";

/** The API's CONNECT_FAILED (oauth_callback.py), for an answer that never arrived. */
export const SKV_CONNECT_FAILED =
  "Ett tekniskt fel uppstod när anslutningen till Skatteverket skulle slutföras. Försök ansluta igen med BankID.";

/** The page that starts a connect; `returnTo` is the in-app path a flow without an opener lands on. */
export function skvAuthorizeUrl(returnTo: string): string {
  return returnTo
    ? `${AUTHORIZE_PATH}?return_to=${encodeURIComponent(returnTo)}`
    : AUTHORIZE_PATH;
}

/** What is left on screen: null while the browser is being sent on. */
export type SkvHopPage = { title: string; message: string | null } | null;

export interface SkvHopDeps {
  /** The signed-in session's token getter; null when signed out. */
  getAccessToken: (() => Promise<string | undefined>) | null;
  fetch?: typeof fetch;
  navigate?: (url: string) => void;
  opener?: () => Pick<Window, "postMessage"> | null;
  close?: () => void;
}

const FAILED_TITLE = "Anslutningen misslyckades";
const failed = (message: string): SkvHopPage => ({
  title: FAILED_TITLE,
  message,
});

function navigateTo(url: string, deps: SkvHopDeps): null {
  (deps.navigate ?? ((target) => window.location.replace(target)))(url);
  return null;
}

async function callApi(path: string, deps: SkvHopDeps): Promise<Response> {
  return (deps.fetch ?? fetch)(apiUrl(path), {
    headers: {
      Accept: "application/json",
      ...(await bearerHeaders(deps.getAccessToken)),
    },
    cache: "no-store",
  });
}

/** Records the flow at the API and sends the browser to Skatteverket. Signed out, it signs in first and comes back. */
export async function startSkvConnect(
  search: string,
  deps: SkvHopDeps,
): Promise<SkvHopPage> {
  const here = `${AUTHORIZE_PATH}${search}`;
  if (!deps.getAccessToken) {
    return navigateTo(`/login?next=${encodeURIComponent(here)}`, deps);
  }
  try {
    const res = await callApi(here, deps);
    if (!res.ok) return failed(await getResponseErrorMessage(res));
    const { redirect } = (await res.json()) as { redirect?: unknown };
    if (typeof redirect === "string") return navigateTo(redirect, deps);
    console.error("[skatteverket] authorize answered without a redirect");
  } catch (error) {
    console.error("[skatteverket] authorize hop failed", error);
  }
  return failed(SKV_CONNECT_FAILED);
}

interface CallbackAnswer {
  redirect?: string;
  outcome?: "success" | "error";
  reason?: string;
  /** The origin the flow started on, where the opener is. */
  origin?: string;
  fallback?: string;
  close?: boolean;
}

/** Finishes a connect with the provider's query string: the opener hears the outcome, and a tab without one moves on. */
export async function finishSkvConnect(
  search: string,
  deps: SkvHopDeps,
): Promise<SkvHopPage> {
  let answer: CallbackAnswer;
  try {
    const res = await callApi(`${CALLBACK_PATH}${search}`, deps);
    if (!res.ok) throw new Error(`skatteverket callback failed: ${res.status}`);
    answer = (await res.json()) as CallbackAnswer;
    if (!answer.redirect && !answer.outcome) {
      throw new Error("skatteverket callback answered without an outcome");
    }
  } catch (error) {
    console.error("[skatteverket] callback hop failed", error);
    answer = { outcome: "error", reason: SKV_CONNECT_FAILED };
  }
  if (answer.redirect) return navigateTo(answer.redirect, deps);

  const ok = answer.outcome === "success";
  const reason = answer.reason ?? SKV_CONNECT_FAILED;
  const page = ok
    ? { title: "Anslutningen lyckades", message: null }
    : failed(reason);
  const origin = answer.origin || window.location.origin;
  const opener = (deps.opener ?? (() => window.opener as Window | null))();
  if (opener) {
    const message: SkvPopupMessage = ok
      ? { type: "skatteverket-oauth-success" }
      : { type: "skatteverket-oauth-error", reason };
    opener.postMessage(message, origin);
    if (answer.close) (deps.close ?? (() => window.close()))();
  } else if (answer.fallback) {
    // Replaced, so Back cannot run the spent code again.
    navigateTo(`${origin}${answer.fallback}`, deps);
  }
  return page;
}
