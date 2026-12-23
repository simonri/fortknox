import { createFileRoute, notFound } from "@tanstack/react-router";
import { ContractRevenueRegister } from "@/components/bokslut/ContractRevenueRegister";
import { contractRevenueEnabled } from "@/lib/env/contract-revenue-switch";

/**
 * /bookkeeping/year-end/pagaende-arbeten: pågående arbeten (K3 kapitel 23). 404 while the switch is off.
 * Port of Accounted's src/app/(dashboard)/bookkeeping/year-end/pagaende-arbeten/page.tsx.
 */
export const Route = createFileRoute(
  "/_app/bookkeeping/year-end/pagaende-arbeten",
)({
  component: ContractRevenuePage,
});

function ContractRevenuePage() {
  if (!contractRevenueEnabled()) throw notFound();
  return <ContractRevenueRegister />;
}
