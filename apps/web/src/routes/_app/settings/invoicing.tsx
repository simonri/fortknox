import { createFileRoute } from "@tanstack/react-router";
import { InvoicingSettingsContent } from "@/components/settings/sections/InvoicingSettingsContent";

export const Route = createFileRoute("/_app/settings/invoicing")({
  component: InvoicingSettingsPage,
});

function InvoicingSettingsPage() {
  return <InvoicingSettingsContent />;
}
