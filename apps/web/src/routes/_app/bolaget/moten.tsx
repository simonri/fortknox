import { createFileRoute, notFound } from "@tanstack/react-router";
import { MeetingsRegister } from "@/components/bolaget/MeetingsRegister";
import { useBolagetHubAccess } from "@/lib/bolaget/use-hub-access";

/** /bolaget/moten: Möten och protokoll (bolagsstämmor, styrelsemöten, per capsulam). 404 outside BOLAGET_COMPANY_IDS and for a form without an aktiebok. */
export const Route = createFileRoute("/_app/bolaget/moten")({
  component: MeetingsPage,
});

function MeetingsPage() {
  const access = useBolagetHubAccess();
  if (!access) return null;
  if (!access.money) throw notFound();
  return <MeetingsRegister />;
}
