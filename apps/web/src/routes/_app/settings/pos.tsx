import { createFileRoute } from "@tanstack/react-router";
import { PosSalesSettingsContent } from "@/components/settings/sections/PosSalesSettingsContent";

export const Route = createFileRoute("/_app/settings/pos")({
  component: PosSalesSettingsPage,
});

function PosSalesSettingsPage() {
  return <PosSalesSettingsContent />;
}
