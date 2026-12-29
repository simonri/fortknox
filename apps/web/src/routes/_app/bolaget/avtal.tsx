import { createFileRoute, notFound } from "@tanstack/react-router";
import { CommitmentsRegister } from "@/components/commitments/CommitmentsRegister";
import { useBolagetHubAccess } from "@/lib/bolaget/use-hub-access";

/** /bolaget/avtal: Avtal och åtaganden, the Avtal tab of Bolaget. 404 for a company outside BOLAGET_COMPANY_IDS. */
export const Route = createFileRoute("/_app/bolaget/avtal")({
  component: AgreementsPage,
});

function AgreementsPage() {
  const access = useBolagetHubAccess();
  if (!access) return null;
  if (!access.agreements) throw notFound();
  return <CommitmentsRegister />;
}
