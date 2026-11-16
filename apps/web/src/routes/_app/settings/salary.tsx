import { createFileRoute } from "@tanstack/react-router";
import { SalarySettingsContent } from "@/components/settings/sections/SalarySettingsContent";

export const Route = createFileRoute("/_app/settings/salary")({
  component: SalarySettingsPage,
});

function SalarySettingsPage() {
  return <SalarySettingsContent />;
}
