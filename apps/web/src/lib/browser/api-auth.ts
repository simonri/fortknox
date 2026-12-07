/**
 * The bearer token for the browser helpers that call the API with plain `fetch` (downloadFile, postAction,
 * panelRequest). Accounted's helpers rode the Supabase session cookie on a same-origin `/api/...` path; Fortknox's
 * API is a separate origin that authenticates with the Auth0 access token, the one the generated client's request
 * interceptor sends (providers/auth.tsx registers the same getter here).
 *
 * The token goes only to the API's own origin: a helper pointed at any other URL (a presigned storage link) sends
 * the request exactly as given. A relative URL is resolved the way `fetch` resolves it, against the document, so
 * `/api/...` on the web app's own origin never carries the token (and with no document it is not an API URL).
 */
import { apiBaseUrl } from "@/lib/api-base-url";

type TokenGetter = () => Promise<string | undefined>;

let tokenGetter: TokenGetter | null = null;

/** Registered by the auth provider while signed in; null when signed out. */
export function setBrowserRequestToken(next: TokenGetter | null): void {
  tokenGetter = next;
}

/** The registered getter, for a helper that hands it to another transport (lib/auth/sign-out.ts). */
export function browserRequestToken(): TokenGetter | null {
  return tokenGetter;
}

function isApiUrl(url: string): boolean {
  let base: URL;
  let target: URL;
  try {
    base = new URL(apiBaseUrl());
    target = new URL(url, globalThis.location?.href);
  } catch {
    return false;
  }
  return (
    target.origin === base.origin &&
    target.pathname.startsWith(base.pathname.replace(/\/+$/, ""))
  );
}

/** `init` with the Authorization header added when `url` is an API URL and a token is at hand. A failing token
 *  lookup sends the request without one, and the route's 401 is reported like any other refusal. */
export async function withApiAuth(
  url: string,
  init: RequestInit,
): Promise<RequestInit> {
  if (!tokenGetter || !isApiUrl(url)) return init;
  let token: string | undefined;
  try {
    token = await tokenGetter();
  } catch {
    token = undefined;
  }
  if (!token) return init;
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${token}`);
  return { ...init, headers };
}
