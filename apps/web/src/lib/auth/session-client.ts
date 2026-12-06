import { apiUrl } from "@/lib/api-base-url";
import { bearerHeaders } from "@/lib/auth/auth-callback";
import { clearBrowserStorage } from "@/lib/auth/clear-browser-storage";
import {
  SESSION_AUTH_METHOD_HINT_COOKIE,
  SESSION_TIMEOUT_COOKIE,
  SIGN_OUT_EVERYWHERE_UNCONFIRMED_REASON,
} from "@/lib/auth/session-timeout-shared";

/**
 * Browser half of Accounted's server-held session (src/lib/auth/session-client.ts, auth.api.05). The sign-out
 * helpers were ported early by auth.delta.01; the rest of the file is auth.api.05's.
 */

export interface AuthClientError {
  code?: string;
  message: string;
  message_en?: string;
  status: number;
}

const NETWORK_ERROR: AuthClientError = {
  code: "network_error",
  message: "Kunde inte nå servern. Kontrollera anslutningen och försök igen.",
  message_en:
    "Could not reach the server. Check your connection and try again.",
  status: 0,
};

/** The access-token getter of the auth context (providers/auth). */
export type AccessTokenGetter = () => Promise<string | undefined>;

/** The auth context's logout (providers/auth): ends this browser's Auth0 session and lands on `returnTo`. */
export type LeaveSession = (options: { returnTo: string }) => void;

/**
 * Cookies that only mean something while a session exists, cleared with it so nothing identifying stays behind
 * (CASA 6.6.1). Accounted's logout route deleted them server-side; in Fortknox the browser holds them. The language
 * cookie stays (a display preference).
 */
export const SESSION_BOUND_COOKIES = [
  "gnubok-company-id",
  "gnubok-home-ok",
  "gnubok-company-picked",
  "gnubok-books-gate",
  SESSION_TIMEOUT_COOKIE,
  SESSION_AUTH_METHOD_HINT_COOKIE,
  "gnubok-session-cookie",
] as const;

function clearSessionBoundCookies(): void {
  if (typeof document === "undefined") return;
  const present = new Set(
    document.cookie
      .split(";")
      .map((part) => part.split("=")[0]?.trim())
      .filter(Boolean),
  );
  for (const name of SESSION_BOUND_COOKIES) {
    if (present.has(name)) {
      try {
        // biome-ignore lint/suspicious/noDocumentCookie: the SPA holds these cookies; Accounted's logout route deleted them
        document.cookie = `${name}=; path=/; max-age=0`;
      } catch {
        // Cookie access can be blocked; nothing else to do.
      }
    }
  }
}

function toClientError(status: number, body: unknown): AuthClientError {
  const envelope = (body as { error?: unknown } | null)?.error;
  if (envelope && typeof envelope === "object") {
    const { code, message, message_en } = envelope as Record<string, unknown>;
    return {
      ...(typeof code === "string" ? { code } : {}),
      message:
        typeof message === "string" && message ? message : "Något gick fel.",
      ...(typeof message_en === "string" ? { message_en } : {}),
      status,
    };
  }
  return {
    message:
      typeof envelope === "string" && envelope ? envelope : "Något gick fel.",
    status,
  };
}

/**
 * Sign out: the API revokes the session at the identity provider, then the browser's session-bound cookies and its
 * storage go (sessionStorage, localStorage minus the display preferences; lib/auth/clear-browser-storage.ts).
 * `scope: 'local'` (the default) ends this browser's session; 'global' ends every session of the user, on every
 * device. Returns an error only when the server could not be asked at all; a 401 means the session was already gone,
 * which is the goal. `revoked` is the server's word that the auth server ended the session(s): false when it refused,
 * null when unknown.
 */
export async function signOut(
  getAccessToken: AccessTokenGetter | null,
  options: { scope?: "global" | "local" } = {},
): Promise<{ error: AuthClientError | null; revoked: boolean | null }> {
  let error: AuthClientError | null = null;
  let data: { revoked?: boolean } | null = null;
  try {
    const response = await fetch(apiUrl("/auth/logout"), {
      method: "POST",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        accept: "application/json",
        ...(await bearerHeaders(getAccessToken)),
      },
      body: JSON.stringify({ scope: options.scope ?? "local" }),
    });
    let body: unknown = null;
    try {
      body = await response.json();
    } catch {
      body = null;
    }
    if (response.ok) {
      data = (body as { data?: { revoked?: boolean } } | null)?.data ?? null;
    } else {
      error = toClientError(response.status, body);
    }
  } catch {
    error = NETWORK_ERROR;
  }
  clearSessionBoundCookies();
  clearBrowserStorage();
  const gone = !error || error.status === 401;
  const revoked = typeof data?.revoked === "boolean" ? data.revoked : null;
  return { error: gone ? null : error, revoked };
}

/**
 * "Logga ut från alla enheter": end every session of the user at the auth server, this one included, and leave for
 * /login. This browser is signed out either way (`leave` ends its Auth0 session); when the auth server did not
 * confirm the rest (refused, rate limited, not reached), /login says the other devices may still be signed in, since
 * this is what people press after losing a device, and what a password change that could not confirm the other
 * devices sends them to (POST /account/password).
 */
export async function signOutEverywhereAndLeave(
  getAccessToken: AccessTokenGetter | null,
  leave: LeaveSession,
): Promise<void> {
  const { error, revoked } = await signOut(getAccessToken, { scope: "global" });
  leave({
    returnTo:
      error || revoked === false
        ? `/login?reason=${SIGN_OUT_EVERYWHERE_UNCONFIRMED_REASON}`
        : "/login",
  });
}
