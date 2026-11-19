import { createFileRoute } from "@tanstack/react-router";
import { BankingSettingsContent } from "@/components/settings/sections/BankingSettingsContent";

/**
 * /settings/banking. Port of Accounted's src/app/(dashboard)/settings/banking/page.tsx.
 * Fortknox: the page wrapped BankingSettingsContent in a Suspense because its useSearchParams (the OAuth callback's
 * ?select_accounts) would otherwise de-opt the Next route to client rendering. The router-state useSearchParams never
 * suspends, so the boundary does not carry over (as on /reconciliation).
 */
export const Route = createFileRoute("/_app/settings/banking")({
  component: BankingSettingsPage,
});

function BankingSettingsPage() {
  return <BankingSettingsContent />;
}
