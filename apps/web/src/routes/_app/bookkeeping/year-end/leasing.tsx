import { createFileRoute, notFound } from "@tanstack/react-router";
import { FinanceLeaseRegister } from "@/components/bokslut/FinanceLeaseRegister";
import { financeLeaseEnabled } from "@/lib/env/finance-lease-switch";

/**
 * /bookkeeping/year-end/leasing: finansiella leasingavtal (K3 kapitel 20). 404 while the switch is off.
 * Port of Accounted's src/app/(dashboard)/bookkeeping/year-end/leasing/page.tsx.
 */
export const Route = createFileRoute("/_app/bookkeeping/year-end/leasing")({
  component: FinanceLeasesPage,
});

function FinanceLeasesPage() {
  if (!financeLeaseEnabled()) throw notFound();
  return <FinanceLeaseRegister />;
}
