import { createFileRoute } from "@tanstack/react-router";
import { BrandSettingsContent } from "@/components/settings/sections/BrandSettingsContent";

export const Route = createFileRoute("/_app/settings/brand")({
  component: BrandSettingsPage,
});

function BrandSettingsPage() {
  return <BrandSettingsContent />;
}
