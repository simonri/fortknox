import { apiUrl } from "@/lib/api-base-url";
import { bearerHeaders } from "@/lib/auth/auth-callback";
import { clearBrowserStorage } from "@/lib/auth/clear-browser-storage";
import {
  SESSION_AUTH_METHOD_HINT_COOKIE,
  SESSION_TIMEOUT_COOKIE,
  SIGN_OUT_EVERYWHERE_UNCONFIRMED_REASON,
} from "@/lib/auth/session-timeout-shared";
import { apiFetch } from "@/lib/extensions/api-fetch";

/**
 * Browser half of Accounted's server-held session (src/lib/auth/session-client.ts). The sign-out helpers were ported
 * early by auth.delta.01, the rest by auth.api.05.
 *
 * Accounted's helpers called the /api/auth/* routes with the session cookie and returned errors shaped like the
 * supabase-js ones the pages handle ({ code, message, status }: classifyAuthError and getErrorMessage read exactly
 * those). Fortknox signs in, verifies codes and steps up MFA in Auth0's Universal Login, so the sign-in, OTP, OAuth,
 * SSO, anonymous, TOTP enrolment and security-key ceremony helpers have no counterpart (their routes are replaced,
 * auth.api.04); the reads and the unenrolment go to the API with the Auth0 bearer token (apiFetch).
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

interface CallResult<T> {
  data: T | null;
  error: AuthClientError | null;
}

async function call<T>(
  path: string,
  init: { method: "GET" | "POST"; body?: unknown },
): Promise<CallResult<T>> {
  let response: Response;
  try {
    response = await apiFetch(path, {
      method: init.method,
      cache: "no-store",
      headers:
        init.method === "POST"
          ? { "Content-Type": "application/json", accept: "application/json" }
          : { accept: "application/json" },
      ...(init.method === "POST"
        ? { body: JSON.stringify(init.body ?? {}) }
        : {}),
    });
  } catch {
    return { data: null, error: NETWORK_ERROR };
  }

  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok)
    return { data: null, error: toClientError(response.status, body) };
  return {
    data: ((body as { data?: T } | null)?.data ?? null) as T | null,
    error: null,
  };
}

// ---------------------------------------------------------------------------
// The signed-in user

export interface AssuranceLevels {
  currentLevel: string | null;
  nextLevel: string | null;
}

export interface SessionUser {
  id: string;
  email: string | null;
  new_email: string | null;
  is_anonymous: boolean;
  /** Only has_password, bankid_linked and mfa_exempt_until. */
  app_metadata: Record<string, unknown>;
  aal: AssuranceLevels;
}

/** The signed-in user, or null without a session (or when unreachable). */
export async function fetchSessionUser(): Promise<SessionUser | null> {
  const { data } = await call<SessionUser>("/auth/me", { method: "GET" });
  return data;
}

// ---------------------------------------------------------------------------
// MFA

export interface MfaFactor {
  id: string;
  factor_type: string;
  status: string;
  friendly_name: string | null;
}

export interface MfaStatus extends AssuranceLevels {
  factors: MfaFactor[];
}

export async function fetchMfaStatus(): Promise<MfaStatus | null> {
  const { data } = await call<MfaStatus>("/auth/mfa", { method: "GET" });
  return data;
}

/** The verified TOTP factor, if the user has one. */
export function verifiedTotpFactor(status: MfaStatus | null): MfaFactor | null {
  return (
    status?.factors.find(
      (factor) => factor.factor_type === "totp" && factor.status === "verified",
    ) ?? null
  );
}

/** Verified security-key (WebAuthn) factors, crm#1448. */
export function verifiedWebauthnFactors(status: MfaStatus | null): MfaFactor[] {
  return (
    status?.factors.filter(
      (factor) =>
        factor.factor_type === "webauthn" && factor.status === "verified",
    ) ?? []
  );
}

export async function unenrollFactor(
  factorId: string,
): Promise<{ error: AuthClientError | null }> {
  const { error } = await call("/auth/mfa/unenroll", {
    method: "POST",
    body: { factorId },
  });
  return { error };
}

/** The identity provider refused because the session is below AAL2 (step up via /mfa/verify). */
export function isInsufficientAal(error: AuthClientError | null): boolean {
  if (!error) return false;
  return (
    error.code === "insufficient_aal" ||
    /aal2/i.test(error.message) ||
    /aal2/i.test(error.message_en ?? "")
  );
}

// ---------------------------------------------------------------------------
// Sign-out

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
  // Every other tab of this origin shares the sign-in, so it is signed out too: tell them, so they drop their own
  // per-tab state now instead of whenever they next ask the server.
  if (gone) announceSignedOut();
  const revoked = typeof data?.revoked === "boolean" ? data.revoked : null;
  return { error: gone ? null : error, revoked };
}

const SIGNED_OUT_CHANNEL = "gnubok-signed-out";

/**
 * Identifies this tab on the channel: BroadcastChannel delivers to every other channel object of the origin,
 * including ones in the SAME tab, and the signing-out tab must not be redirected by its own announcement (it is
 * already on its way to its own destination). Not a secret; Math.random is enough (crypto.randomUUID is missing
 * outside secure contexts, i.e. a plain-http self-hosted install).
 */
const TAB_ID = Math.random().toString(36).slice(2);

function announceSignedOut(): void {
  if (typeof BroadcastChannel === "undefined") return;
  try {
    const channel = new BroadcastChannel(SIGNED_OUT_CHANNEL);
    channel.postMessage({ type: "signed-out", from: TAB_ID });
    channel.close();
  } catch {
    // Best effort: other tabs still find out on their next server call.
  }
}

/** Called when ANOTHER tab of this origin signed out. Returns an unsubscribe function. */
export function onSignedOutElsewhere(listener: () => void): () => void {
  if (typeof BroadcastChannel === "undefined") return () => {};
  const channel = new BroadcastChannel(SIGNED_OUT_CHANNEL);
  channel.onmessage = (
    event: MessageEvent<{ type?: string; from?: string }>,
  ) => {
    if (event.data?.type === "signed-out" && event.data.from !== TAB_ID)
      listener();
  };
  return () => channel.close();
}

/**
 * Leave with a full page load rather than a client-side navigation, so nothing rendered for the previous session
 * (client caches, component state) survives in memory.
 */
export function reloadTo(destination: string): void {
  window.location.assign(destination);
}

/**
 * Sign out, then leave for `destination`. Fortknox: `leave` is the auth context's logout, which ends this browser's
 * Auth0 session and lands on `destination` with a full page load (Accounted's reloadTo after its cookie sign-out).
 */
export async function signOutAndNavigate(
  getAccessToken: AccessTokenGetter | null,
  leave: LeaveSession,
  destination: string,
  options: { scope?: "global" | "local" } = {},
): Promise<{ error: AuthClientError | null; revoked: boolean | null }> {
  const result = await signOut(getAccessToken, options);
  leave({ returnTo: destination });
  return result;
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
