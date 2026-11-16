import { createFileRoute } from "@tanstack/react-router";
import { TemplatesSettingsContent } from "@/components/settings/sections/TemplatesSettingsContent";

export const Route = createFileRoute("/_app/settings/templates")({
  component: TemplatesSettingsPage,
});

function TemplatesSettingsPage() {
  return <TemplatesSettingsContent />;
}
