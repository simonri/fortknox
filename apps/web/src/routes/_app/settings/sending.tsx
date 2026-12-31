import { createFileRoute } from "@tanstack/react-router";
import { SendingSettingsContent } from "@/components/settings/sections/SendingSettingsContent";

export const Route = createFileRoute("/_app/settings/sending")({
  component: SendingSettingsPage,
});

function SendingSettingsPage() {
  return <SendingSettingsContent />;
}
