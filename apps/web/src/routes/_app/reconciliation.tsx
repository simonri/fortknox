import { createFileRoute } from "@tanstack/react-router";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import { ReconciliationWorkspace } from "@/components/reconciliation/ReconciliationWorkspace";

/**
 * /reconciliation. Fiscal periods are loaded here so the period picker has
 * them on first paint (same as the focused reports); the page itself is a
 * client workspace over the reconciliation API.
 *
 * Port of Accounted's src/app/(dashboard)/reconciliation/page.tsx; its loading.tsx is the route's pendingComponent.
 * Fortknox: the server component read fiscal_periods for the picker's first paint and wrapped the workspace in a
 * Suspense for useSearchParams. Neither carries over: the route has no server read (FyPicker reads the company's
 * cached periods, the same list) and the router-state search params need no boundary.
 */
export const Route = createFileRoute("/_app/reconciliation")({
  component: ReconciliationPage,
  pendingComponent: ListPageSkeleton,
});

function ReconciliationPage() {
  return <ReconciliationWorkspace />;
}
