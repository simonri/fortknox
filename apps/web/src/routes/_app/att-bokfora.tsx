import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { ToBookList } from "@/components/bookkeeping/ToBookList";
import { useBookingScreenEnabled, useCompany } from "@/contexts/CompanyContext";
import type { CompanyDashboardContext } from "@/lib/dashboard/context";
import { dashboardContextQuery } from "@/lib/dashboard/query";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * /att-bokfora: one list of what waits to be booked (bank rows and the
 * documents Inkommande asks about), per company behind
 * BOOKING_SCREEN_COMPANY_IDS like the booking screen it opens. Outside the
 * rollout the address goes to Hem, where the queues it gathers are.
 *
 * Port of Accounted's src/app/(dashboard)/att-bokfora/page.tsx. Fortknox: both rollouts are the dashboard context's.
 * redirectInvoicerOffPage waits for auth's invoicer page guard (FOLLOWUPS), as on the other dashboard pages.
 */
export const Route = createFileRoute("/_app/att-bokfora")({
  component: ToBookRoute,
});

function ToBookRoute() {
  const { company } = useCompany();
  const open = useBookingScreenEnabled() && company !== null;
  const { data } = useQuery(dashboardContextQuery());
  const gate = (data as CompanyDashboardContext | undefined)?.navGate;
  useReplaceRedirect(open ? null : "/");
  if (!open || !gate) return null;
  return <ToBookList inkorgV2Enabled={gate.inkorgV2Enabled === true} />;
}
