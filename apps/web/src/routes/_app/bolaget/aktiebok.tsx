import { createFileRoute, notFound } from "@tanstack/react-router";
import { ShareRegister } from "@/components/bolaget/ShareRegister";
import { useBolagetHubAccess } from "@/lib/bolaget/use-hub-access";

/** /bolaget/aktiebok: Aktiebok (ABL 5-6 kap.). 404 outside BOLAGET_COMPANY_IDS and for a form without an aktiebok. */
export const Route = createFileRoute("/_app/bolaget/aktiebok")({
  component: ShareRegisterPage,
});

function ShareRegisterPage() {
  const access = useBolagetHubAccess();
  if (!access) return null;
  if (!access.registers) throw notFound();
  return <ShareRegister />;
}
