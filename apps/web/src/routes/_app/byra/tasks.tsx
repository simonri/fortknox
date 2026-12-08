import { useQuery } from "@tanstack/react-query";
import { createFileRoute, useRouterState } from "@tanstack/react-router";
import ByraTasksView from "@/components/byra/ByraTasksView";
import { DashboardLoading } from "@/components/shell/DashboardLoading";
import { byraTasksQuery } from "@/lib/byra/query";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * Byrå cockpit: Uppgifter (#4152). The firm's recurring tasks per client,
 * computed for the week in the URL (`?week=` any day of it, this week by
 * default). Byrå team members only, like the rest of the cockpit; what each
 * member sees follows the clients they reach.
 *
 * Fortknox: loadByraTasksPage is GET /byra/tasks with the URL's `week` (byraTasksQuery); a caller outside a byrå team
 * is sent to `/` as the page redirected, and the signed-out case is the _app layout's.
 */
export const Route = createFileRoute("/_app/byra/tasks")({
  component: ByraTasksPage,
});

function ByraTasksPage() {
  const searchStr = useRouterState({ select: (s) => s.location.searchStr });
  // typeof params.week === 'string' ? params.week : null: a repeated param was an array there.
  const weeks = new URLSearchParams(searchStr).getAll("week");
  const week = weeks.length === 1 ? weeks[0] : null;
  const { data, error, isPlaceholderData } = useQuery(byraTasksQuery(week));
  useReplaceRedirect(data?.redirect);

  // A failed read throws into the page boundary, as the server component threw into error.tsx.
  if (error) throw error;
  if (!data) return <DashboardLoading />;
  if (data.redirect !== null) return null;

  return <ByraTasksView data={data} navigating={isPlaceholderData} />;
}
