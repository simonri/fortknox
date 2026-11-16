import { dashboardContextOptions } from "@fortknox/client";
import { useQuery } from "@tanstack/react-query";
import {
  createFileRoute,
  Outlet,
  useLocation,
  useNavigate,
  useRouter,
} from "@tanstack/react-router";
import { useEffect } from "react";
import { DashboardLoading } from "@/components/shell/DashboardLoading";
import { DashboardPageBoundary } from "@/components/shell/DashboardPageBoundary";
import { DashboardShell } from "@/components/shell/DashboardShell";
import { AppErrorBoundary } from "@/components/system/AppErrorBoundary";
import { client } from "@/lib/client";
import {
  type DashboardContext,
  hasPendingInviteCookie,
  resolveDashboardShell,
} from "@/lib/dashboard/context";
import { useAuth } from "@/providers/auth";

/**
 * The dashboard layout (Accounted's src/app/(dashboard)/layout.tsx). The server half of the layout is
 * GET /dashboard/context (api.web_shell.dashboard); this route renders one of its three shells and makes the
 * redirects that depend on the route (lib/dashboard/context.ts resolveDashboardShell).
 *
 * The route sets no errorComponent or pendingComponent of its own: TanStack would wrap the whole layout in them.
 * error.tsx and loading.tsx sat inside the layout, around the page, which is DashboardPageBoundary around the
 * Outlet; an error of the layout itself reaches AppError in the root layout's AppOutletBoundary, as it reached
 * app/error.tsx.
 */
export const Route = createFileRoute("/_app")({
  component: DashboardLayout,
});

function DashboardLayout() {
  const { isLoading, isAuthenticated, user } = useAuth();
  const navigate = useNavigate();
  const router = useRouter();
  const { pathname } = useLocation();

  const {
    data,
    error,
    isLoading: isContextLoading,
  } = useQuery({
    ...dashboardContextOptions({
      client,
      query: {
        pending_invite: hasPendingInviteCookie(),
        host: typeof window !== "undefined" ? window.location.host : undefined,
      },
    }),
    enabled: isAuthenticated,
  });
  const context = data as DashboardContext | undefined;
  const decision = context ? resolveDashboardShell(context, pathname) : null;

  useEffect(() => {
    if (!isLoading && !isAuthenticated) {
      navigate({ to: "/login" });
    }
  }, [isLoading, isAuthenticated, navigate]);

  // Next's redirect() from the layout: replace, never push.
  useEffect(() => {
    if (decision?.kind === "bounce") window.location.replace(decision.url);
    else if (decision?.kind === "redirect") router.history.replace(decision.to);
  }, [decision?.kind, decision, router]);

  // A failed layout read (e.g. the active company could not be resolved) escaped Accounted's (dashboard)/error.tsx,
  // which never catches its own sibling layout, to the app-wide boundary: one hard reload, then the manual fallback.
  if (error) {
    return (
      <AppErrorBoundary
        error={error instanceof Error ? error : new Error(String(error))}
        scope="app"
      />
    );
  }

  if (
    isLoading ||
    isContextLoading ||
    !isAuthenticated ||
    !user ||
    !context ||
    decision?.kind !== "render"
  ) {
    return <DashboardLoading />;
  }

  return (
    <DashboardShell context={context} showSignpost={decision.showSignpost}>
      <DashboardPageBoundary>
        <Outlet />
      </DashboardPageBoundary>
    </DashboardShell>
  );
}
