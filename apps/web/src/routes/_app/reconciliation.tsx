import { createFileRoute, redirect } from "@tanstack/react-router";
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
 *
 * The Avstämning account list merged into Konton (2026-10-18): the bare
 * address lands on that list; ?account= still opens one account's
 * reconciliation here. The query string is forwarded (?autorun=1).
 * Fortknox: Accounted's next.config.ts redirect (temporary, `missing` the
 * account query) as a replace from the route, as the other next.config
 * redirects became (web_shell.delta.03, src/lib/navigation/__tests__/reconciliation-redirect.test.ts).
 * Next's matchHas counts the key as present only when its value is truthy: an
 * empty `account` still redirects, a repeated key (an array) does not.
 */
export const Route = createFileRoute("/_app/reconciliation")({
  beforeLoad: ({ location }) => {
    const accounts = new URLSearchParams(location.searchStr).getAll("account");
    if (accounts.length === 0 || (accounts.length === 1 && accounts[0] === ""))
      throw redirect({ href: `/accounts${location.searchStr}`, replace: true });
  },
  component: ReconciliationPage,
  pendingComponent: ListPageSkeleton,
});

function ReconciliationPage() {
  return <ReconciliationWorkspace />;
}
