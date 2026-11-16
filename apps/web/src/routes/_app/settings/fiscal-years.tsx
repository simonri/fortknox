import { createFileRoute } from "@tanstack/react-router";
import { FiscalYearsSettingsContent } from "@/components/settings/sections/FiscalYearsSettingsContent";

export const Route = createFileRoute("/_app/settings/fiscal-years")({
  component: FiscalYearsSettingsPage,
});

function FiscalYearsSettingsPage() {
  return <FiscalYearsSettingsContent />;
}
