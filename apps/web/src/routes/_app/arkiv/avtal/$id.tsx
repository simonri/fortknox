import { createFileRoute, notFound } from "@tanstack/react-router";
import { AgreementRecord } from "@/components/arkiv/AgreementRecord";
import { useArkivAccess } from "@/lib/arkiv/use-arkiv-access";

/**
 * /arkiv/avtal/[id]: one agreement with its facts, payments, dates and history. Next remounted the page on another
 * id; the key does that here.
 */
export const Route = createFileRoute("/_app/arkiv/avtal/$id")({
  component: AgreementPage,
});

function AgreementPage() {
  const { id } = Route.useParams();
  const access = useArkivAccess();
  if (!access) return null;
  if (!access.brain) throw notFound();
  return <AgreementRecord key={id} agreementId={id} />;
}
