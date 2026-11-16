import { createFileRoute } from "@tanstack/react-router";
import { TaxSettingsContent } from "@/components/settings/sections/TaxSettingsContent";

export const Route = createFileRoute("/_app/settings/tax")({
  component: TaxSettingsPage,
});

function TaxSettingsPage() {
  return <TaxSettingsContent />;
}
