import { Badge } from "@fortknox/ui/components/badge";
import { TD_CLASS, TH_CLASS } from "@fortknox/ui/components/dry-table";
import { PageHeader } from "@fortknox/ui/components/page-header";
import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { DashboardLoading } from "@/components/shell/DashboardLoading";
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
 * signed-out visitor to /login.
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

  const stats = [
    { label: t("stats_clients"), value: clients.length },
    { label: t("stats_attention"), value: needsAction },
    { label: t("stats_deadlines"), value: urgentDeadlines },
  ];

  return (
    <div className="space-y-8">
      <PageHeader title={overview.team.name || t("home_title")} />

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        {stats.map((stat) => (
          <div key={stat.label} className="rounded-lg border border-border p-4">
            <div className="text-xs text-muted-foreground">{stat.label}</div>
            <div className="mt-1 font-display text-xl tabular-nums">
              {stat.value}
            </div>
          </div>
        ))}
      </div>

      <section className="space-y-4">
        <h2 className="text-sm font-medium uppercase tracking-wider text-muted-foreground">
          {t("deadlines_title")}
        </h2>
        {deadlineRows.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            {t("deadlines_empty")}
          </p>
        ) : (
          <div className="overflow-x-auto">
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
                      <td
                        className={cn(TD_CLASS, "font-medium text-foreground")}
                      >
                        {row.name}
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
                          <span className="text-muted-foreground tabular-nums">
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
