import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dashboard/DashboardRouteShell.tsx (reports.web.01), mounted by the shell (web_shell.web.01): renders its
 * children until the owner ports it. The real shell swaps in `onboarding` on /onboarding/books.
 */
export function DashboardRouteShell({
  children,
}: {
  children: ReactNode;
  onboarding: ReactNode;
}) {
  markPortStub(
    "src/components/dashboard/DashboardRouteShell.tsx:DashboardRouteShell",
  );
  return <>{children}</>;
}
