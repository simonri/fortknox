/**
 * The pure parts of the session-timeout controller (Accounted's src/components/auth/SessionTimeoutController.tsx,
 * auth.web.02), kept apart from the component so they can be tested on their own.
 */
import {
  SESSION_TIMEOUT_REASON_HEADER,
  type SessionAuthMethod,
  type SessionTimeoutClientState,
  type SessionTimeoutReason,
} from "@/lib/auth/session-timeout-shared";

/** The API's heartbeat (Accounted's /api/auth/heartbeat). */
export const HEARTBEAT_ENDPOINT = "/auth/heartbeat";

/** When the session ends and why: whichever of the absolute and idle limits comes first (0 disables a limit). */
export function timeoutDeadline(
  state: SessionTimeoutClientState,
  lastActivityAt: number,
): { at: number; reason: SessionTimeoutReason } {
  const absoluteAt =
    state.absoluteTimeoutMs > 0
      ? state.startedAt + state.absoluteTimeoutMs
      : Number.POSITIVE_INFINITY;
  const idleAt =
    state.idleTimeoutMs > 0
      ? lastActivityAt + state.idleTimeoutMs
      : Number.POSITIVE_INFINITY;

  return absoluteAt <= idleAt
    ? { at: absoluteAt, reason: "absolute" }
    : { at: idleAt, reason: "idle" };
}

/**
 * The reason of an expired-session 401: `idle` only when the API says so, anything else is `absolute`, as in
 * Accounted. Accounted read the x-session-timeout-reason header only; Fortknox's API is another origin in
 * development, where the browser hides that header unless CORS exposes it, so the body's `error.reason` (both the
 * heartbeat's and the session gate's 401 carry it) is read first and the header second.
 */
export function expiredReason(
  body: unknown,
  headers: Headers | null | undefined,
): SessionTimeoutReason {
  const error =
    body && typeof body === "object"
      ? (body as { error?: unknown }).error
      : undefined;
  const fromBody =
    error && typeof error === "object"
      ? (error as { reason?: unknown }).reason
      : undefined;
  const reason = fromBody ?? headers?.get(SESSION_TIMEOUT_REASON_HEADER);
  return reason === "idle" ? "idle" : "absolute";
}

/** The /login URL an expired session lands on: the reason, the sign-in method, and `next` unless it is "/". */
export function sessionExpiredLoginUrl(
  location: Pick<Location, "origin" | "pathname" | "search">,
  reason: SessionTimeoutReason,
  method: SessionAuthMethod,
): string {
  const url = new URL("/login", location.origin);
  url.searchParams.set("reason", reason);
  url.searchParams.set("method", method);
  const next = location.pathname + location.search;
  if (next !== "/") url.searchParams.set("next", next);
  return url.toString();
}

/** The server's state moved onto this browser's clock (Accounted's applyServerState offset). */
export function toLocalClock(
  state: SessionTimeoutClientState,
  now: number,
): SessionTimeoutClientState {
  const clockOffset = now - state.serverNow;
  return {
    ...state,
    startedAt: state.startedAt + clockOffset,
    lastActivityAt: state.lastActivityAt + clockOffset,
    serverNow: now,
  };
}
