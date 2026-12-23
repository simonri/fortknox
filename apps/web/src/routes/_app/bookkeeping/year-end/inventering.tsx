import { useQuery } from "@tanstack/react-query";
import { createFileRoute, notFound } from "@tanstack/react-router";
import { StockCountRegister } from "@/components/bokslut/StockCountRegister";
import type { CompanyDashboardContext } from "@/lib/dashboard/context";
import { dashboardContextQuery } from "@/lib/dashboard/query";

/**
 * /bookkeeping/year-end/inventering: the year-end stock count
 * (inventeringslista, LIV 1955:257), next to the other bokslut registers.
 * 404 unless the company is in BOLAGET_COMPANY_IDS.
 *
 * Port of Accounted's src/app/(dashboard)/bookkeeping/year-end/inventering/page.tsx. Fortknox: stockCountEnabledFor
 * reads BOLAGET_COMPANY_IDS alone, as bolagetMoneyEnabled does, which the dashboard context's navGate carries.
 */
export const Route = createFileRoute("/_app/bookkeeping/year-end/inventering")({
  component: StockCountPage,
});

function StockCountPage() {
  const { data } = useQuery(dashboardContextQuery());
  const gate = (data as CompanyDashboardContext | undefined)?.navGate;
  if (!gate) return null;
  if (!gate.bolagetMoneyEnabled) throw notFound();
  return <StockCountRegister />;
}
