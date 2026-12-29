import { createFileRoute, notFound } from "@tanstack/react-router";
import { CapitalEvents } from "@/components/bolaget/CapitalEvents";
import { useBolagetHubAccess } from "@/lib/bolaget/use-hub-access";

/** /bolaget/kapital: Kapital och utdelning (ABL 12-13, 17-18, 20 kap.; KU31). 404 outside BOLAGET_COMPANY_IDS and for a form without an aktiebok. */
export const Route = createFileRoute("/_app/bolaget/kapital")({
  component: CapitalEventsPage,
});

function CapitalEventsPage() {
  const access = useBolagetHubAccess();
  if (!access) return null;
  if (!access.money) throw notFound();
  return <CapitalEvents />;
}
