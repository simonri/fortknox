import { createFileRoute } from "@tanstack/react-router";
import { TeamPanel } from "@/components/settings/TeamPanel";

export const Route = createFileRoute("/_app/settings/team")({
  component: TeamSettingsPage,
});

function TeamSettingsPage() {
  return <TeamPanel />;
}
