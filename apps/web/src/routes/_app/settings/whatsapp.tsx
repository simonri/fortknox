import { createFileRoute } from "@tanstack/react-router";
import { WhatsAppSettingsContent } from "@/components/settings/sections/WhatsAppSettingsContent";

export const Route = createFileRoute("/_app/settings/whatsapp")({
  component: WhatsAppSettingsPage,
});

function WhatsAppSettingsPage() {
  return <WhatsAppSettingsContent />;
}
