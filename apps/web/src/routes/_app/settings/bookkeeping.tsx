import { createFileRoute } from "@tanstack/react-router";
import { BookkeepingSettingsContent } from "@/components/settings/sections/BookkeepingSettingsContent";

export const Route = createFileRoute("/_app/settings/bookkeeping")({
  component: BookkeepingSettingsPage,
});

function BookkeepingSettingsPage() {
  return <BookkeepingSettingsContent />;
}
