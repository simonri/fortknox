import { createFileRoute, notFound } from "@tanstack/react-router";
import { useBolagetHubAccess } from "@/lib/bolaget/use-hub-access";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * /commitments: Avtal och åtaganden moved under Bolaget as its Avtal tab
 * (/bolaget/avtal); an old link lands there. 404 for a company outside
 * BOLAGET_COMPANY_IDS, as before.
 */
export const Route = createFileRoute("/_app/commitments")({
  component: CommitmentsPage,
});

function CommitmentsPage() {
  const access = useBolagetHubAccess();
  useReplaceRedirect(access?.agreements ? "/bolaget/avtal" : null);
  if (access && !access.agreements) throw notFound();
  return null;
}
