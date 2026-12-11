"use client";

import { isStartPagePath, type StartPagePath } from "@/lib/company/start-page";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * Post-login landing (WL-14): asks the server where this session should land
 * when the auth flow has no explicit destination. Byrå staff on their byrå's
 * home domain get '/clients' (the cockpit); everyone else their start page in
 * the active company (lib/company/start-page.ts), '/' unless they chose
 * another. ANY failure (offline, 4xx, malformed payload) degrades to '/', so
 * the flow can never be worse than today's hardcoded push.
 *
 * The answer is whitelisted client-side: only the cockpit and the known start
 * pages are ever returned, so a compromised or confused response cannot
 * redirect the user anywhere else.
 *
 * Fortknox: Accounted fetched its own /api/clients/landing with the session
 * cookie, so the route read the brand host from the request. Here it is
 * GET /clients/landing (api.teams.endpoints) over apiFetch, which carries the
 * bearer token to the API's own origin, so the host the app is served on is
 * sent as ?host= (as GET /brand takes it).
 */
export async function resolvePostLoginDestination(): Promise<
  "/clients" | StartPagePath
> {
  try {
    const host = encodeURIComponent(window.location.host);
    const res = await apiFetch(`/clients/landing?host=${host}`, {
      cache: "no-store",
    });
    if (!res.ok) return "/";
    const payload = (await res.json()) as { data?: { destination?: unknown } };
    const destination = payload?.data?.destination;
    if (destination === "/clients") return "/clients";
    return isStartPagePath(destination) ? destination : "/";
  } catch {
    return "/";
  }
}
