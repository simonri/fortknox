import { createFileRoute, notFound } from "@tanstack/react-router";
import { ArkivAgreements } from "@/components/arkiv/ArkivAgreements";
import { useArkivAccess } from "@/lib/arkiv/use-arkiv-access";

/** /arkiv/avtal: the company's agreements as Arkiv derived them (phase 4),
 * with the next expected payment and the dates that went into Viktiga datum,
 * each pointing back at its page. 404 outside the rollout. */
export const Route = createFileRoute("/_app/arkiv/avtal/")({
  component: ArkivAgreementsPage,
});

function ArkivAgreementsPage() {
  const access = useArkivAccess();
  if (!access) return null;
  if (!access.brain) throw notFound();
  return <ArkivAgreements />;
}
