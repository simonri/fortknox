import { createFileRoute } from "@tanstack/react-router";
import ChartOfAccountsManager from "@/components/bookkeeping/ChartOfAccountsManager";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";

/**
 * Kontoplan (chart of accounts): its own page in the Redovisning group, peer to
 * Bokföring. It is reference/configuration (activate/add/edit accounts, browse
 * the BAS catalog), not a daily task, so it lives beside the ledger rather than
 * as a co-equal tab inside it. Balances/lookup stay in Rapporter (Huvudbok).
 *
 * The manager owns the whole page chrome (concept scene 30 header with the
 * BAS-version chip and the actions) since every control needs client state.
 *
 * Fortknox: loading.tsx is the route's pendingComponent (PLAN 4.7).
 */
export const Route = createFileRoute("/_app/chart-of-accounts")({
  component: ChartOfAccountsPage,
  pendingComponent: ListPageSkeleton,
});

function ChartOfAccountsPage() {
  return <ChartOfAccountsManager />;
}
