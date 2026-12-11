import { createFileRoute } from "@tanstack/react-router";
import { BankPaymentsSettingsContent } from "@/components/settings/sections/BankPaymentsSettingsContent";

/** Kopplingar → Betalningar via banken (company verification, payable accounts). */
export const Route = createFileRoute("/_app/settings/bank-payments")({
  component: BankPaymentsSettingsPage,
});

function BankPaymentsSettingsPage() {
  return <BankPaymentsSettingsContent />;
}
