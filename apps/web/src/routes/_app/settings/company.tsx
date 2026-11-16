import { createFileRoute } from "@tanstack/react-router";
import { CompanySettingsContent } from "@/components/settings/sections/CompanySettingsContent";

export const Route = createFileRoute("/_app/settings/company")({
  component: CompanySettingsPage,
});

function CompanySettingsPage() {
  return <CompanySettingsContent />;
}
