import { createFileRoute } from "@tanstack/react-router";
import { useEffect, useRef } from "react";
import { AuthPageSkeleton } from "@/components/auth/AuthPageSkeleton";
import { finishCallback } from "@/lib/auth/auth-callback";
import { useAuth } from "@/providers/auth";

/*
 * The page half of Accounted's GET /auth/callback route (src/app/(auth)/auth/callback/route.ts; the API half is
 * POST /auth/callback, DECISIONS 2026-11-16 auth.api.01). Auth0's redirect returns through the SDK, which lands
 * here with the sign-in's query (the auth pages pass this path as the login's returnTo); mail links land here
 * directly. The page forwards an Auth0 ticket to its tenant page, otherwise POSTs the query (with the bearer when
 * a session came out of the sign-in), applies the cookie writes and hard-navigates, as the route's 307 did
 * (lib/auth/auth-callback.ts finishCallback).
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
  const { isLoading, isAuthenticated, getAccessToken, logout } = useAuth();
  const started = useRef(false);

  useEffect(() => {
    if (isLoading || started.current) return;
    started.current = true;
    const params = new URLSearchParams(window.location.search);
    // The bearer comes from this render's auth context: the API client's interceptor is registered by the
    // provider's own effect, which runs after this one in the commit where the session settles.
    void finishCallback(params, {
      getAccessToken: isAuthenticated ? getAccessToken : null,
      endSession: (returnTo) => logout({ returnTo }),
    });
  }, [isLoading, isAuthenticated, getAccessToken, logout]);

  return <AuthPageSkeleton />;
}
