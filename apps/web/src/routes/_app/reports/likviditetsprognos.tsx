import { createFileRoute } from "@tanstack/react-router";
import { LikviditetsprognosView } from "@/components/reports/LikviditetsprognosView";
import { ReportsLoading } from "@/components/reports/ReportsLoading";

/**
 * Likviditetsprognos (accounted#136): the 13-week liquidity forecast. Not a
 * period report, so it owns its route like the kassaflödesanalys and starts
 * today; the report catalog links here.
 */
export const Route = createFileRoute("/_app/reports/likviditetsprognos")({
  component: LikviditetsprognosView,
  pendingComponent: ReportsLoading,
});
