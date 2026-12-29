import { createFileRoute, notFound } from "@tanstack/react-router";
import { BolagetOverview } from "@/components/bolaget/BolagetOverview";
import { bolagetHubOpen } from "@/lib/bolaget/hub";
import { useBolagetHubAccess } from "@/lib/bolaget/use-hub-access";

/**
 * /bolaget: the overview of the Bolaget registers, one line each. 404 for a
 * company with neither half open (outside BOLAGET_COMPANY_IDS).
 */
export const Route = createFileRoute("/_app/bolaget/")({
  component: BolagetPage,
});

function BolagetPage() {
  const access = useBolagetHubAccess();
  if (!access) return null;
  if (!bolagetHubOpen(access)) throw notFound();
  return <BolagetOverview access={access} />;
}
