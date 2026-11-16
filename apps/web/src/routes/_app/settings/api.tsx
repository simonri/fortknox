import { createFileRoute } from "@tanstack/react-router";
import { ApiSettingsContent } from "@/components/settings/sections/ApiSettingsContent";

// Accounted's src/app/(dashboard)/settings/api/page.tsx.
export const Route = createFileRoute("/_app/settings/api")({
  component: ApiSettingsPage,
});

function ApiSettingsPage() {
  return <ApiSettingsContent />;
}
