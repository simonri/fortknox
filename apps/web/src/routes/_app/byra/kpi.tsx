import { PageHeader } from "@fortknox/ui/components/page-header";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute, useRouterState } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import ByraKpiView from "@/components/byra/ByraKpiView";
import { DashboardLoading } from "@/components/shell/DashboardLoading";
import { EmptyByraClients } from "@/components/ui/empty-state";
import { byraKpiQuery } from "@/lib/byra/query";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * Byrå cockpit: Nyckeltal (WL-16). Aggregated cross-client KPI view: period
 * preset + company chips in the URL (shareable, server-refetched), summary
 * tiles, merged monthly chart, and a sortable per-client table. Byrå team
 * members only, like the rest of the cockpit.
 *
 * Fortknox: fetchByraKpiOverview is GET /byra/kpi with the page's `period` and `companies` params; a filter change
 * re-reads it (Next re-rendered the server page).
 */
export const Route = createFileRoute("/_app/byra/kpi")({
  component: ByraKpiPage,
});

function ByraKpiPage() {
  const searchStr = useRouterState({ select: (s) => s.location.searchStr });
  const {
    data: overview,
    error,
    isPlaceholderData,
  } = useQuery(byraKpiQuery(searchStr));
  useReplaceRedirect(overview?.redirect);
  const t = useTranslations("byra");

  // A failed read throws into the page boundary, as the server component threw into error.tsx.
  if (error) throw error;
  if (!overview) return <DashboardLoading />;
  if (overview.redirect !== null) return null;

  return (
    <div className="space-y-8">
      <PageHeader title={t("kpi_title")} />
      {overview.allClients.length === 0 ? (
        <EmptyByraClients />
      ) : (
        <ByraKpiView
          preset={overview.preset}
          allClients={overview.allClients}
          selectedIds={overview.selectedIds}
          rows={overview.rows}
          months={overview.months}
          refetching={isPlaceholderData}
        />
      )}
    </div>
  );
}
