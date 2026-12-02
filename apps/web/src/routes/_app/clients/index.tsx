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
 * Fortknox: fetchClientOverview(..., { includeAttest: true }) is GET /byra/overview?attest=1, which also answers the
 * switch campaign the server page computed (switchCampaign, switchDaysLeft) as `bankSwitchCampaign`. ClientsTable
 * and NewClientCompanyButton sat beside the page (app/(dashboard)/clients/); they live in components/clients/ here.
 * Button size="toolbar" is written as "sm" on the current kit (FOLLOWUPS tenancy.delta.01 kit gaps).
 */
export const Route = createFileRoute("/_app/clients/")({
  component: ClientsPage,
});

function ClientsPage() {
  const { data: overview, error } = useQuery(
    byraOverviewQuery({ includeAttest: true }),
  );
  // Not a byrå team member: the cockpit is byrå-exclusive in v1.
  useReplaceRedirect(overview?.redirect);
  const t = useTranslations("clients");

  // A failed read throws into the page boundary, as the server component threw into error.tsx.
  if (error) throw error;
  if (!overview) return <DashboardLoading />;
  if (overview.redirect !== null) return null;

  const canCreate = overview.role === "owner" || overview.role === "admin";
  // The bank connection switch campaign: the column and the nudges show
  // while it is on. The route behind the nudge checks the caller's write role
  // in each client company.
  const bankSwitchCampaign = overview.bankSwitchCampaign;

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
      <ClientsTable
        clients={overview.clients}
        bankSwitchCampaign={bankSwitchCampaign}
        canEditClientNumber={canCreate}
        canCreate={canCreate}
      />
    </div>
  );
}
