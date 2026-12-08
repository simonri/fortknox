import { createFileRoute } from "@tanstack/react-router";
import { AttestSettingsContent } from "@/components/settings/sections/AttestSettingsContent";

/** Bokföring → Attest: the attest policy for supplier invoices. */
export const Route = createFileRoute("/_app/settings/attest")({
  component: AttestSettingsPage,
});

function AttestSettingsPage() {
  return <AttestSettingsContent />;
}
