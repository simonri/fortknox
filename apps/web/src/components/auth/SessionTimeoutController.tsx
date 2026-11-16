/**
 * Port of Accounted's src/components/auth/SessionTimeoutController.tsx: the browser half of the server-authoritative
 * session timeout. It polls the API's heartbeat, records activity, shares it across tabs over a BroadcastChannel,
 * warns before the deadline and ends the session when it passes.
 *
 * Fortknox: the heartbeat is the API's GET/POST /auth/heartbeat through the generated API client (bearer token),
 * where Accounted fetched its own origin's /api/auth/heartbeat with the session cookie. Expiry ends the Auth0
 * session itself (auth.logout with a returnTo), not only the SDK's cache: the API keeps refusing an expired Auth0
 * session id (DECISIONS 2026-11-16 auth.api.03), so only a new Auth0 session signs back in, where Accounted's local
 * signOut was enough because its middleware cleared the server cookies.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { resetAnalyticsIdentity } from "@/lib/analytics/reset";
import {
  expiredReason,
  HEARTBEAT_ENDPOINT,
  sessionExpiredLoginUrl,
  timeoutDeadline,
  toLocalClock,
} from "@/lib/auth/session-timeout-client";
import {
  SESSION_TIMEOUT_CHANNEL,
  type SessionTimeoutClientState,
  type SessionTimeoutReason,
} from "@/lib/auth/session-timeout-shared";
import { client } from "@/lib/client";
import { useAuth } from "@/providers/auth";
import { SessionTimeoutModal } from "./SessionTimeoutModal";

const ACTIVITY_HEARTBEAT_INTERVAL_MS = 15_000;
const SERVER_RESYNC_INTERVAL_MS = 60_000;
const ACTIVITY_EVENTS = [
  "pointerdown",
  "keydown",
  "scroll",
  "touchstart",
] as const;

type Warning = { reason: SessionTimeoutReason; seconds: number };

type HeartbeatAnswer =
  | { kind: "ok"; state: SessionTimeoutClientState }
  | { kind: "expired"; reason: SessionTimeoutReason }
  | { kind: "failed" };

async function callHeartbeat(method: "GET" | "POST"): Promise<HeartbeatAnswer> {
  const options = { url: HEARTBEAT_ENDPOINT, cache: "no-store" as const };
  const { data, error, response } =
    method === "GET" ? await client.get(options) : await client.post(options);
  if (response?.status === 401) {
    return { kind: "expired", reason: expiredReason(error, response.headers) };
  }
  if (!response?.ok) return { kind: "failed" };
  return {
    kind: "ok",
    state: (data as { data: SessionTimeoutClientState }).data,
  };
}

export function SessionTimeoutController() {
  const auth = useAuth();
  const logoutRef = useRef(auth.logout);
  logoutRef.current = auth.logout;
  const [warning, setWarning] = useState<Warning | null>(null);
  const [isExtending, setIsExtending] = useState(false);
  const stateRef = useRef<SessionTimeoutClientState | null>(null);
  const lastActivityAtRef = useRef(0);
  const lastHeartbeatAtRef = useRef(0);
  const heartbeatInFlightRef = useRef(false);
  const expiringRef = useRef(false);
  const warningOpenRef = useRef(false);
  const channelRef = useRef<BroadcastChannel | null>(null);

  const expire = useCallback((reason: SessionTimeoutReason) => {
    if (expiringRef.current) return;
    expiringRef.current = true;
    resetAnalyticsIdentity();

    const method = stateRef.current?.method ?? "password";
    // Auth0's logout ends its session and lands on /login, as Accounted's local signOut plus location.assign did.
    logoutRef.current({
      returnTo: sessionExpiredLoginUrl(window.location, reason, method),
    });
  }, []);

  const applyServerState = useCallback((state: SessionTimeoutClientState) => {
    if (!state.enabled) {
      stateRef.current = null;
      lastActivityAtRef.current = 0;
      warningOpenRef.current = false;
      setWarning(null);
      return;
    }

    const local = toLocalClock(state, Date.now());
    stateRef.current = local;
    lastActivityAtRef.current = local.lastActivityAt;
  }, []);

  const syncFromServer = useCallback(async () => {
    try {
      const answer = await callHeartbeat("GET");
      if (answer.kind === "expired") {
        expire(answer.reason);
        return;
      }
      if (answer.kind !== "ok") return;
      applyServerState(answer.state);
    } catch {
      // A later resync or protected request will retry server enforcement.
    }
  }, [applyServerState, expire]);

  const sendHeartbeat = useCallback(
    async (showProgress = false) => {
      if (heartbeatInFlightRef.current || !stateRef.current) return false;
      heartbeatInFlightRef.current = true;
      if (showProgress) setIsExtending(true);

      try {
        const answer = await callHeartbeat("POST");
        if (answer.kind === "expired") {
          expire(answer.reason);
          return false;
        }
        if (answer.kind !== "ok") return false;
        applyServerState(answer.state);
        lastHeartbeatAtRef.current = Date.now();
        warningOpenRef.current = false;
        setWarning(null);
        channelRef.current?.postMessage({
          type: "heartbeat",
          state: answer.state,
        });
        return true;
      } catch {
        return false;
      } finally {
        heartbeatInFlightRef.current = false;
        if (showProgress) setIsExtending(false);
      }
    },
    [applyServerState, expire],
  );

  const recordActivity = useCallback(() => {
    const state = stateRef.current;
    if (!state || warningOpenRef.current || expiringRef.current) return;

    const now = Date.now();
    lastActivityAtRef.current = now;
    channelRef.current?.postMessage({ type: "activity", at: now });

    if (now - lastHeartbeatAtRef.current >= ACTIVITY_HEARTBEAT_INTERVAL_MS) {
      void sendHeartbeat();
    }
  }, [sendHeartbeat]);

  useEffect(() => {
    void syncFromServer();

    const channel =
      typeof BroadcastChannel === "undefined"
        ? null
        : new BroadcastChannel(SESSION_TIMEOUT_CHANNEL);
    channelRef.current = channel;
    if (channel) {
      channel.onmessage = (
        event: MessageEvent<{
          type: "activity" | "heartbeat" | "expired";
          at?: number;
          reason?: SessionTimeoutReason;
          state?: SessionTimeoutClientState;
        }>,
      ) => {
        // 'expired' comes from notifySessionExpired(): a data request hit the
        // middleware 401 before our own timers noticed, which is the normal
        // order of events in a backgrounded tab where they are throttled.
        if (event.data.type === "expired") {
          expire(event.data.reason === "idle" ? "idle" : "absolute");
        } else if (event.data.type === "heartbeat" && event.data.state) {
          applyServerState(event.data.state);
          lastHeartbeatAtRef.current = Date.now();
          warningOpenRef.current = false;
          setWarning(null);
        } else if (
          event.data.type === "activity" &&
          typeof event.data.at === "number" &&
          !warningOpenRef.current
        ) {
          lastActivityAtRef.current = Math.max(
            lastActivityAtRef.current,
            event.data.at,
          );
        }
      };
    }

    for (const eventName of ACTIVITY_EVENTS) {
      window.addEventListener(eventName, recordActivity, { passive: true });
    }

    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") void syncFromServer();
    };
    document.addEventListener("visibilitychange", onVisibilityChange);

    const timer = window.setInterval(() => {
      const state = stateRef.current;
      if (!state) return;
      const deadline = timeoutDeadline(state, lastActivityAtRef.current);
      const remainingMs = deadline.at - Date.now();

      if (remainingMs <= 0) {
        expire(deadline.reason);
        return;
      }

      if (state.warningMs > 0 && remainingMs <= state.warningMs) {
        warningOpenRef.current = true;
        setWarning({
          reason: deadline.reason,
          seconds: Math.max(1, Math.ceil(remainingMs / 1000)),
        });
      } else if (warningOpenRef.current) {
        warningOpenRef.current = false;
        setWarning(null);
      }
    }, 1000);
    const resyncTimer = window.setInterval(() => {
      if (document.visibilityState === "visible") void syncFromServer();
    }, SERVER_RESYNC_INTERVAL_MS);

    return () => {
      window.clearInterval(timer);
      window.clearInterval(resyncTimer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      for (const eventName of ACTIVITY_EVENTS) {
        window.removeEventListener(eventName, recordActivity);
      }
      channel?.close();
      channelRef.current = null;
    };
  }, [applyServerState, expire, recordActivity, syncFromServer]);

  if (!warning) return null;

  return (
    <SessionTimeoutModal
      reason={warning.reason}
      seconds={warning.seconds}
      isExtending={isExtending}
      onContinue={() => {
        if (warning.reason === "absolute") {
          expire("absolute");
        } else {
          lastActivityAtRef.current = Date.now();
          void sendHeartbeat(true);
        }
      }}
    />
  );
}
