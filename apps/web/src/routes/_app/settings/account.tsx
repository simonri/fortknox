import { createFileRoute } from "@tanstack/react-router";
import { AccountSettingsContent } from "@/components/settings/sections/AccountSettingsContent";

// Accounted's src/app/(dashboard)/settings/account/page.tsx.
export const Route = createFileRoute("/_app/settings/account")({
  component: AccountSettingsPage,
});

function AccountSettingsPage() {
  return <AccountSettingsContent />;
}
