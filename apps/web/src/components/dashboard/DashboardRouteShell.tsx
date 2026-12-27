"use client";

// Port of Accounted's src/components/dashboard/DashboardRouteShell.tsx.

import type { ReactNode } from "react";
import { usePathname } from "@/lib/navigation/use-search-params";
import { BOOKS_PATH } from "@/lib/onboarding/books-gate";

/** Shared layouts persist across navigation, so chrome follows the live route. */
export function DashboardRouteShell({
  children,
  onboarding,
}: {
  children: ReactNode;
  onboarding: ReactNode;
}) {
  const pathname = usePathname();
  const isBooksOnboarding =
    pathname === BOOKS_PATH || pathname.startsWith(`${BOOKS_PATH}/`);

  return isBooksOnboarding ? onboarding : children;
}
