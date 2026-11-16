import { createFileRoute } from "@tanstack/react-router";
import { ConnectionsSettingsContent } from "@/components/settings/sections/ConnectionsSettingsContent";

export const Route = createFileRoute("/_app/settings/connections")({
  component: ConnectionsSettingsPage,
});

function ConnectionsSettingsPage() {
  return <ConnectionsSettingsContent />;
}
