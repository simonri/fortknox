import { CatchBoundary, isNotFound, useMatches } from "@tanstack/react-router";
import { type ReactNode, Suspense } from "react";
import { DashboardError } from "@/components/shell/DashboardError";
import { DashboardLoading } from "@/components/shell/DashboardLoading";

/**
 * Where Accounted's src/app/(dashboard)/error.tsx and loading.tsx sat: inside the dashboard layout, around the page
 * (Next nests layout > error boundary > Suspense > page). A page that throws or suspends renders DashboardError or
 * DashboardLoading inside the shell, so the sidebar and frame stay up; an error of the shell itself is not caught
 * here and reaches the app-wide boundary (AppError, in the root layout's AppOutletBoundary), as the layout's own
 * errors reached app/error.tsx. A navigation clears the error, as Next's segment boundary did on a new pathname.
 *
 * The reset key is the presented leaf match (route plus path), not the location: the location changes a render
 * before the Outlet switches to the new page, so a location key would clear the error, re-render the old page and
 * catch it again under the new key.
 */
export function DashboardPageBoundary({ children }: { children: ReactNode }) {
  const page = useMatches({ select: (matches) => matches.at(-1)?.id });
  return (
    <CatchBoundary
      getResetKey={() => page ?? ""}
      errorComponent={DashboardError}
      onCatch={(error) => {
        // A notFound() belongs to the router's not-found handling, as in TanStack's own route boundary.
        if (isNotFound(error)) throw error;
      }}
    >
      <Suspense fallback={<DashboardLoading />}>{children}</Suspense>
    </CatchBoundary>
  );
}
