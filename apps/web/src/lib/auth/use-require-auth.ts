import { useNavigate } from "@tanstack/react-router";
import { useEffect } from "react";
import { useAuth } from "@/providers/auth";

/**
 * A page outside the dashboard layout that needs a signed-in user: what its server component's
 * `if (!user) redirect('/login')` did. True once the user is known to be signed in; until then the page renders its
 * loading state, and a signed-out visitor is sent to /login (a replace, as redirect() was).
 */
export function useRequireAuth(): boolean {
  const { isLoading, isAuthenticated } = useAuth();
  const navigate = useNavigate();
  useEffect(() => {
    if (!isLoading && !isAuthenticated) {
      navigate({ to: "/login", replace: true });
    }
  }, [isLoading, isAuthenticated, navigate]);
  return !isLoading && isAuthenticated;
}
