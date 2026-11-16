import { createFileRoute } from "@tanstack/react-router";
import { MembersSettingsContent } from "@/components/settings/sections/MembersSettingsContent";

export const Route = createFileRoute("/_app/settings/members")({
  component: MembersSettingsPage,
});

function MembersSettingsPage() {
  return <MembersSettingsContent />;
}
