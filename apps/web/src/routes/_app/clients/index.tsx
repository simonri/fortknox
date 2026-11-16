import { Button } from "@fortknox/ui/components/button";
import { PageHeader } from "@fortknox/ui/components/page-header";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute, Link } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import ClientsTable from "@/components/clients/ClientsTable";
import NewClientCompanyButton from "@/components/clients/NewClientCompanyButton";
import { DashboardLoading } from "@/components/shell/DashboardLoading";
import { byraOverviewQuery } from "@/lib/clients/query";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * Byrå cockpit: the client list (WL-14). Five urgency-sorted columns per
 * client company; byrå team members only: everyone else is redirected to the
 * dashboard (the API mirrors this with 403). Read-first (WL-09): this page
 * only aggregates; acting on a client happens by jumping in, which switches
 * the active company.
 *
 * Fortknox: fetchClientOverview is GET /byra/overview. ClientsTable and NewClientCompanyButton sat beside the page
 * (app/(dashboard)/clients/); they live in components/clients/ here.
 */
export const Route = createFileRoute("/_app/clients/")({
  component: ClientsPage,
});

function ClientsPage() {
  const { data: overview, error } = useQuery(byraOverviewQuery());
  // Not a byrå team member: the cockpit is byrå-exclusive in v1.
  useReplaceRedirect(overview?.redirect);
  const t = useTranslations("clients");

  // A failed read throws into the page boundary, as the server component threw into error.tsx.
  if (error) throw error;
  if (!overview) return <DashboardLoading />;
  if (overview.redirect !== null) return null;

  const canCreate = overview.role === "owner" || overview.role === "admin";

  return (
    <div className="space-y-8">
      <PageHeader
        title={t("title")}
        action={
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              variant="ghost"
              className="text-muted-foreground"
              asChild
            >
              <Link to="/clients/access">{t("access_link")}</Link>
            </Button>
            {canCreate && <NewClientCompanyButton />}
          </div>
        }
      />
      <ClientsTable clients={overview.clients} />
    </div>
  );
}
