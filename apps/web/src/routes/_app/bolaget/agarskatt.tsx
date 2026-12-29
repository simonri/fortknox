import { createFileRoute, notFound } from "@tanstack/react-router";
import { OwnerTax } from "@/components/bolaget/OwnerTax";
import { useBolagetHubAccess } from "@/lib/bolaget/use-hub-access";

/** /bolaget/agarskatt: Ägarskatt och närstående (K10 underlag, owner loans and ABL 21 kap., KU20). 404 outside BOLAGET_COMPANY_IDS and for a form without an aktiebok. */
export const Route = createFileRoute("/_app/bolaget/agarskatt")({
  component: OwnerTaxPage,
});

function OwnerTaxPage() {
  const access = useBolagetHubAccess();
  if (!access) return null;
  if (!access.money) throw notFound();
  return <OwnerTax />;
}
