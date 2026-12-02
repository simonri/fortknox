import { Badge } from "@fortknox/ui/components/badge";
import { TD_CLASS, TH_CLASS } from "@fortknox/ui/components/dry-table";
import { PageHeader } from "@fortknox/ui/components/page-header";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { DashboardLoading } from "@/components/shell/DashboardLoading";
import { EmptyByraClients } from "@/components/ui/empty-state";
import { byraOverviewQuery } from "@/lib/clients/query";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import { cn, formatDate } from "@/lib/utils";

/**
 * Byrå cockpit home (Hem): the general overview the lean sidebar opens on.
 * Aggregates the same client-overview data as /clients into a glance:
 * client count, companies needing action, and the nearest deadline per
 * client. Byrå team members only, like the rest of the cockpit.
 *
 * Fortknox: the server component's fetchClientOverview is GET /byra/overview; the dashboard layout already sends a
 * signed-out visitor to /login. EmptyByraClients takes canCreate and the home description once web_shell's
 * empty-state.tsx is at the pin (FOLLOWUPS tenancy.delta.01 kit gaps).
 */
export const Route = createFileRoute("/_app/byra/")({
  component: ByraHomePage,
});

function ByraHomePage() {
  const { data: overview, error } = useQuery(byraOverviewQuery());
  useReplaceRedirect(overview?.redirect);
  const t = useTranslations("byra");
  const tClients = useTranslations("clients");

  // A failed read throws into the page boundary, as the server component threw into error.tsx.
  if (error) throw error;
  if (!overview) return <DashboardLoading />;
  if (overview.redirect !== null) return null;

  const clients = overview.clients;
  if (clients.length === 0) {
    // No clients yet: the way to the first one, not a line of zeros.
    return (
      <div className="space-y-8">
        <PageHeader title={overview.team.name || t("home_title")} />
        <EmptyByraClients />
      </div>
    );
  }
  const needsAction = clients.filter(
    (c) => c.unbookedCount > 0 || c.inboxCount > 0,
  ).length;
  const urgentDeadlines = clients.filter(
    (c) => c.nextDeadline && c.nextDeadline.urgency !== "upcoming",
  ).length;

  // One row per client with an open deadline, most urgent first.
  const urgencyRank = { overdue: 0, action_needed: 1, upcoming: 2 } as const;
  const deadlineRows = clients
    .filter((c) => c.nextDeadline)
    .sort((a, b) => {
      const rank =
        urgencyRank[a.nextDeadline!.urgency] -
        urgencyRank[b.nextDeadline!.urgency];
      if (rank !== 0) return rank;
      return a.nextDeadline!.dueDate.localeCompare(b.nextDeadline!.dueDate);
    })
    .slice(0, 5);

  return (
    <div className="space-y-8">
      <PageHeader title={overview.team.name || t("home_title")} />

      {/* One line from the counts, where a strip of number cards stood: what waits first, in the strong ink. */}
      <p className="text-base text-muted-foreground">
        <span className="font-medium text-foreground">
          {t("home_summary_attention", { count: needsAction })}
        </span>
        {" · "}
        {t("home_summary_deadlines", { count: urgentDeadlines })}
        {" · "}
        {t("home_summary_clients", { count: clients.length })}
      </p>

      <section className="space-y-4">
        <h2 className="text-sm font-medium text-muted-foreground">
          {t("deadlines_title")}
        </h2>
        {deadlineRows.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            {t("deadlines_empty")}
          </p>
        ) : (
          <div className="-mx-2 overflow-x-auto">
            <table className="w-full border-collapse text-[13px]">
              <thead>
                <tr>
                  <th className={TH_CLASS}>{tClients("col_company")}</th>
                  <th className={TH_CLASS}>{tClients("col_next_deadline")}</th>
                </tr>
              </thead>
              <tbody className="stagger-enter">
                {deadlineRows.map((row) => {
                  const deadline = row.nextDeadline!;
                  return (
                    <tr
                      key={row.companyId}
                      className="transition-colors duration-150 hover:bg-secondary/35"
                    >
                      <td className={TD_CLASS}>
                        <span className="whitespace-nowrap font-medium text-foreground">
                          {row.name}
                        </span>
                      </td>
                      <td className={TD_CLASS}>
                        <span className="flex items-center gap-2">
                          {deadline.urgency === "overdue" && (
                            <Badge variant="destructive">
                              {tClients("deadline_overdue")}
                            </Badge>
                          )}
                          {deadline.urgency === "action_needed" && (
                            <Badge variant="warning">
                              {tClients("deadline_action_needed")}
                            </Badge>
                          )}
                          <span
                            className={cn(
                              "truncate",
                              deadline.urgency === "upcoming" &&
                                "text-muted-foreground",
                            )}
                          >
                            {deadline.title}
                          </span>
                          <span className="whitespace-nowrap text-muted-foreground tabular-nums">
                            {formatDate(deadline.dueDate)}
                          </span>
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
