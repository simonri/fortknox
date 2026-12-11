import { createFileRoute } from "@tanstack/react-router";
import { CollectionsSettingsContent } from "@/components/settings/sections/CollectionsSettingsContent";

export const Route = createFileRoute("/_app/settings/collections")({
  component: CollectionsSettingsPage,
});

function CollectionsSettingsPage() {
  return <CollectionsSettingsContent />;
}
