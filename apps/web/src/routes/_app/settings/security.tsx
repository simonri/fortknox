import { createFileRoute } from "@tanstack/react-router";
import { SecuritySettingsContent } from "@/components/settings/sections/SecuritySettingsContent";

// Accounted's src/app/(dashboard)/settings/security/page.tsx.
export const Route = createFileRoute("/_app/settings/security")({
  component: SecuritySettingsPage,
});

function SecuritySettingsPage() {
  return <SecuritySettingsContent />;
}
