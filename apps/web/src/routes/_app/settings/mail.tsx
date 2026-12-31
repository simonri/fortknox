import { createFileRoute } from "@tanstack/react-router";
import { MailSettingsContent } from "@/components/settings/sections/MailSettingsContent";

export const Route = createFileRoute("/_app/settings/mail")({
  component: MailSettingsPage,
});

function MailSettingsPage() {
  return <MailSettingsContent />;
}
