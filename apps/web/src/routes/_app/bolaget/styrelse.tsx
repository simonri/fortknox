import { createFileRoute, notFound } from "@tanstack/react-router";
import { BoardAndSignatories } from "@/components/bolaget/BoardAndSignatories";
import { useBolagetHubAccess } from "@/lib/bolaget/use-hub-access";

/** /bolaget/styrelse: Styrelse och firmateckning, with the verkliga huvudmän. 404 outside BOLAGET_COMPANY_IDS and for a form without an aktiebok. */
export const Route = createFileRoute("/_app/bolaget/styrelse")({
  component: BoardPage,
});

function BoardPage() {
  const access = useBolagetHubAccess();
  if (!access) return null;
  if (!access.registers) throw notFound();
  return <BoardAndSignatories />;
}
