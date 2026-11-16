import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useRef } from "react";
import { AuthPageSkeleton } from "@/components/auth/AuthPageSkeleton";
import { apiUrl } from "@/lib/api-base-url";
import {
  auth0TicketUrl,
  CALLBACK_QUERY_KEYS,
  type CallbackAnswer,
  callbackDestination,
  cookieAssignments,
} from "@/lib/auth/auth-callback";
import { readInviteCookie } from "@/lib/auth/consume-invite-cookie";
import { persistLoginMethodHint } from "@/lib/auth/login-method";
import { setSessionAuthMethodHint } from "@/lib/auth/session-timeout-shared";
import { withApiAuth } from "@/lib/browser/api-auth";
import { useAuth } from "@/providers/auth";

/*
 * The page half of Accounted's GET /auth/callback route (src/app/(auth)/auth/callback/route.ts; the API half is
 * POST /auth/callback, DECISIONS 2026-11-16 auth.api.01). Auth0's redirect returns through the SDK, which lands
 * here with the sign-in's query (the auth pages pass this path as the login's returnTo); mail links land here
 * directly. The page forwards an Auth0 ticket to its tenant page, otherwise POSTs the query (with the bearer when
 * a session came out of the sign-in), applies the cookie writes and hard-navigates, as the route's 307 did.
 *
 * Two query keys are the web app's own and never reach the API: `method=password` (the login page's email method:
 * the auth-method hints Accounted's login set after signInWithPassword) and `returnTo`, the destination the login
 * and MFA pages honoured themselves after their sign-in, which callbackDestination applies.
 */

export const Route = createFileRoute("/auth/callback")({
  component: AuthCallbackPage,
  pendingComponent: AuthPageSkeleton,
});

function AuthCallbackPage() {
  const { isLoading, isAuthenticated } = useAuth();
  const started = useRef(false);

  useEffect(() => {
    if (isLoading || started.current) return;
    started.current = true;
    const params = new URLSearchParams(window.location.search);
    void finishCallback(params, isAuthenticated);
  }, [isLoading, isAuthenticated]);

  return <AuthPageSkeleton />;
}

async function finishCallback(
  params: URLSearchParams,
  isAuthenticated: boolean,
): Promise<void> {
  const tokenHash = params.get("token_hash");
  const type = params.get("type");
  if (tokenHash) {
    const ticketUrl = auth0TicketUrl(type, tokenHash);
    if (ticketUrl) {
      window.location.replace(ticketUrl);
      return;
    }
  }

  const body: Record<string, string | null> = {};
  for (const key of CALLBACK_QUERY_KEYS) body[key] = params.get(key);
  body.invite_token = readInviteCookie();
  body.host = window.location.host;

  let answer: CallbackAnswer;
  try {
    const url = apiUrl("/auth/callback");
    const res = await fetch(
      url,
      await withApiAuth(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }),
    );
    if (!res.ok) throw new Error(`auth callback failed: ${res.status}`);
    answer = (await res.json()) as CallbackAnswer;
  } catch (error) {
    console.error("[auth/callback] post-login step failed", error);
    const flow = params.get("flow") === "oauth" ? "oauth" : "signup";
    window.location.replace(`/login?error=auth_error&flow=${flow}`);
    return;
  }

  for (const assignment of cookieAssignments(answer)) {
    document.cookie = assignment;
  }
  if (isAuthenticated && params.get("method") === "password") {
    setSessionAuthMethodHint("password");
    persistLoginMethodHint("email");
  }
  window.location.replace(callbackDestination(answer, params.get("returnTo")));
}
